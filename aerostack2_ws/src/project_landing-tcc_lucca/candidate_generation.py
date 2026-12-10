#!/usr/bin/env python3
"""
candidate_generation_node.py

Estagio 1 do pipeline de percepcao do TCC: geracao de candidatos
geometricos de zona de pouso segura, usando apenas o LiDAR.

Pipeline completo planejado (Escolha_Tecnicas_Pipeline_TCC.md):
    1. Voxel Grid (downsampling)                              [OK - este incremento]
    2. Grid-map 2D de elevacao (filtro coarse)                 [proximo incremento]
    3. PCA em vizinhanca esferica, raio expansivel (Octree/KDTree) [OK - este incremento, raio fixo por ora]
    4. Validacao geometrica: inclinacao                        [OK - este incremento]
                            + rugosidade (RMS ao plano)         [proximo incremento]
                            + tamanho (transformada de distancia) [proximo incremento]
    5. Score ponderado (spotgrade)                              [proximo incremento]

Este e o PRIMEIRO INCREMENTO: pipeline minimo (voxel + PCA + inclinacao),
publicando o resultado filtrado em /perception/landing_candidates/points
para visualizacao/validacao no RViz antes de adicionar o resto.

Como rodar (com a simulacao ja de pe):
    ros2 run <pacote> candidate_generation_node.py
    # ou direto:
    python3 candidate_generation_node.py
"""

import numpy as np
import open3d as o3d
import rclpy
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import PointCloud2, PointField
from sensor_msgs_py import point_cloud2 as pc2
from std_msgs.msg import Header
from tf2_ros import Buffer, TransformListener, LookupException, ExtrapolationException
# from tf2_sensor_msgs.tf2_sensor_msgs import do_transform_cloud
from geometry_msgs.msg import PointStamped, Point
from visualization_msgs.msg import Marker, MarkerArray
from std_srvs.srv import Trigger
from geometry_msgs.msg import PoseStamped 
import time
from datetime import datetime

class CandidateGenerationNode(Node):
    """No ROS2 que gera candidatos geometricos de pouso a partir do LiDAR."""

    def __init__(self):
        super().__init__('candidate_generation_node')

        # --- Parametros (ajustaveis via ROS2 param, defaults do doc de escolha de tecnicas) ---
        self.declare_parameter('input_topic', '/x500_px4/sensor_measurements/livox_avia/points')
        self.declare_parameter('output_topic', '/perception/landing_candidates/points')
        self.declare_parameter('voxel_size', 0.06)            # metros
        self.declare_parameter('normal_search_radius', 0.5)   # metros (raio inicial da PCA)
        self.declare_parameter('max_inclination_deg', 15.0)   # limiar de consenso da literatura
        self.declare_parameter('world_frame', 'earth')
        self.world_frame = self.get_parameter('world_frame').value

        self.declare_parameter('max_roughness', 0.10)          # metros (RMS ao plano) -- Loureiro: 0.05-0.20m
        self.declare_parameter('grid_cell_size', 1.0)           # metros -- tamanho da celula do grid coarse
        self.declare_parameter('grid_max_height_range', 0.50)   # metros -- variacao de altura maxima aceita por celula

        # --- Novos parametros (Algorithm 1, Loureiro et al. 2021) ---
        self.declare_parameter('n_search_points', 50)   # quantos pontos aleatorios testar por ciclo
        self.declare_parameter('r_min', 0.3)             # raio inicial (metros)
        self.declare_parameter('r_max', 0.8)             # raio maximo (metros)
        self.declare_parameter('r_step', 0.2)            # incremento do raio a cada iteracao
        self.declare_parameter('n_min_points', 4)        # minimo de pontos p/ aceitar tentar PCA

        self.n_search_points = self.get_parameter('n_search_points').value
        self.r_min = self.get_parameter('r_min').value
        self.r_max = self.get_parameter('r_max').value
        self.r_step = self.get_parameter('r_step').value
        self.n_min_points = self.get_parameter('n_min_points').value

        self.max_roughness = self.get_parameter('max_roughness').value
        self.grid_cell_size = self.get_parameter('grid_cell_size').value
        self.grid_max_height_range = self.get_parameter('grid_max_height_range').value

        # parte do peso distancia
        self.declare_parameter('pose_topic', '/x500_px4/self_localization/pose') # usa self_localiztion e nao groud truth
        self.declare_parameter('spotgrade_d_max', 15.0)  # metros, distancia a partir da qual g4 satura em 0
        self.d_max = self.get_parameter('spotgrade_d_max').value

        self.current_position = None  # np.array([x, y]) -- atualizado pelo pose_callback

        ################ salvando info dos candidatos
        # no __init__, junto dos outros parametros de log:
        self.declare_parameter('history_csv_path', '')
        history_csv_path = self.get_parameter('history_csv_path').value
        self.history_csv = None
        if history_csv_path:
            import csv
            self.history_csv_file = open(history_csv_path, 'w', newline='')
            self.history_csv = csv.writer(self.history_csv_file)
            self.history_csv.writerow([
                'sim_time_s', 'area_id', 'x', 'y', 'spotgrade',
                'radius', 'inclination_deg', 'roughness',
                'drone_x', 'drone_y', 'confirmations', 'foi_atualizado'
            ])

        ###############

        # --- Filtro de densidade minima (protege contra raio grande com poucos pontos) ---
        self.declare_parameter('density_minima', 3.0)   # pontos por m^2, ajustar empiricamente
        self.density_minima = self.get_parameter('density_minima').value

        self.declare_parameter('match_radius', 0.5)   # raio de erro p/ considerar mesma area (metros)
        # --- Limite do cenario de teste (heightmap 15x15m centrado em 0,0) ---
        self.declare_parameter('limite_cenario', 7.0)   # metros, com margem de seguranca da borda
        self.limite_cenario = self.get_parameter('limite_cenario').value
      
        self.match_radius = self.get_parameter('match_radius').value
        self.known_areas = {}       # id -> dict com estatisticas da area
        self._next_area_id = 0

        # --- Pesos do spotgrade (Eq. 6, Loureiro et al. 2021) -- decisao de projeto ---
        self.declare_parameter('spotgrade_w_radius', 0.6)
        self.declare_parameter('spotgrade_w_inclination', 0.8)
        self.declare_parameter('spotgrade_w_roughness', 0.7)
        self.declare_parameter('spotgrade_w_distance', 0.9)  
        self.w_radius = self.get_parameter('spotgrade_w_radius').value
        self.w_inclination = self.get_parameter('spotgrade_w_inclination').value
        self.w_roughness = self.get_parameter('spotgrade_w_roughness').value
        self.w_distance = self.get_parameter('spotgrade_w_distance').value
        ##################

        self.tf_buffer = Buffer()
        self.tf_listener = TransformListener(self.tf_buffer, self)

        input_topic = self.get_parameter('input_topic').value
        output_topic = self.get_parameter('output_topic').value
        self.voxel_size = self.get_parameter('voxel_size').value
        self.normal_search_radius = self.get_parameter('normal_search_radius').value
        self.max_inclination_deg = self.get_parameter('max_inclination_deg').value

        self.sub = self.create_subscription(
            PointCloud2, input_topic, self.cloud_callback, qos_profile_sensor_data)
        self.pub = self.create_publisher(PointCloud2, output_topic, 10)
        self.best_pub = self.create_publisher(PointStamped, '/perception/landing_candidates/best', 10)
        self.marker_pub = self.create_publisher(Marker, '/perception/landing_candidates/marker', 10)
        self.gt_marker_pub = self.create_publisher(MarkerArray, '/perception/ground_truth_zones', 10)
        self.known_areas_pub = self.create_publisher(MarkerArray, '/perception/known_areas', 10)


        pose_topic = self.get_parameter('pose_topic').value
        self.pose_sub = self.create_subscription(
            PoseStamped, pose_topic, self._pose_callback, qos_profile_sensor_data)

        # Zonas planas conhecidas (ground truth, gerar_heightmap_grama.py),
        # convertidas de pixel para coordenadas earth (aproximado -- ajustar
        # se a orientacao linha/coluna estiver invertida na pratica)
        # self.ground_truth_zones = [
        #     {'center': (-4.28,  4.28), 'size': (1.76, 1.76)},
        #     {'center': (-3.11, -2.17), 'size': (1.76, 1.76)},
        #     {'center': ( 3.34,  1.35), 'size': (1.76, 1.76)},
        # ]
    

        self.ground_truth_zones = [
        {'center': (-5.5, -5.5), 'size': (2.5, 2.5), 'color': (0.0, 1.0, 0.0)},  # Zona A -- verde (aceita)
        {'center': (6.0, 0.0),   'size': (1.0, 1.0), 'color': (0.0, 1.0, 0.0)},  # Zona B -- verde (aceita)
        {'center': (0.0, -6.0),  'size': (1.0, 1.0), 'color': (1.0, 0.0, 0.0)},  # Zona C -- vermelha (deve ser rejeitada)
          ]
        # Publica o contorno periodicamente (garante visibilidade mesmo se
        # o RViz conectar depois do primeiro frame)
        self.create_timer(2.0, self._publish_ground_truth_zones)


        self.reset_srv = self.create_service(Trigger, '/perception/reset_candidates', self._reset_callback)

        #sememnte fixa para testes dos pesos
        self.declare_parameter('random_seed', 42)
        np.random.seed(self.get_parameter('random_seed').value)

        self.get_logger().info(
            f'Inscrito em {input_topic}, publicando candidatos em {output_topic}. '
            f'voxel_size={self.voxel_size}m, normal_search_radius={self.normal_search_radius}m, '
            f'max_inclination={self.max_inclination_deg} graus.')

        self.declare_parameter('debug_csv_path', '')
        debug_csv_path = self.get_parameter('debug_csv_path').value
        self.debug_csv = None

        self.t_start = time.time()
        self.t_reset = self.t_start   # atualizado em _reset_callback (inicio da busca)
        self._frame = {}              # estatisticas do quadro atual (preenchidas em _process_cloud)
        self._grow_stats = {}         # estatisticas de _grow_candidates

        self.declare_parameter('timing_csv_path', '')
        timing_csv_path = self.get_parameter('timing_csv_path').value
        self.timing_csv = None
        if timing_csv_path:
            import csv
            self.timing_csv_file = open(timing_csv_path, 'w', newline='')
            self.timing_csv = csv.writer(self.timing_csv_file)
            # As 4 primeiras colunas mantem nome e ordem originais (compativel com plot_executation_time.py).
            # sim_time_s = relogio de parede desde que o no subiu; use t_since_reset_s para alinhar a busca.
            self.timing_csv.writerow([
                'sim_time_s', 'n_search_points', 'downsample_time_ms', 'pca_time_ms',
                't_since_reset_s', 'drone_x', 'drone_y', 'r_max',
                'n_raw', 'n_voxel', 'n_coarse', 'coarse_ms',
                'kdtree_ms', 'pca_loop_ms', 'n_pca_iter',
                'n_sampled', 'n_none', 'n_rough_rej', 'n_accepted', 'n_accepted_in_bounds',
                'n_known', 'n_confirmed', 'frame_total_ms', 'pre_ms', 'post_ms'])

        if debug_csv_path:
            import csv
            self.debug_csv_file = open(debug_csv_path, 'w', newline='')
            self.debug_csv = csv.writer(self.debug_csv_file)
            self.debug_csv.writerow(['x', 'y', 'z', 'radius', 'inclination_deg',
                                      'roughness', 'normal_x', 'normal_y', 'normal_z'])


    def cloud_callback(self, msg: PointCloud2) -> None:
        """Wrapper: mede o tempo total do quadro e grava uma linha no CSV de timing."""
        t_cb = time.perf_counter()
        self._t_cb = t_cb
        self._frame = {}
        self._process_cloud(msg)
        f = self._frame
        if self.timing_csv is None or 'pca_ms' not in f:
            return
        g = self._grow_stats
        pos = self.current_position
        px, py = (float(pos[0]), float(pos[1])) if pos is not None else (float('nan'), float('nan'))
        n_conf = sum(1 for a in self.known_areas.values() if a['confirmations'] >= 10)
        total_ms = (time.perf_counter() - t_cb) * 1000.0
        self.timing_csv.writerow([
            time.time() - self.t_start, self.n_search_points, f['downsample_ms'], f['pca_ms'],
            time.time() - self.t_reset, px, py, self.r_max,
            f['n_raw'], f['n_voxel'], f['n_coarse'], f['coarse_ms'],
            g['kdtree_ms'], g['pca_loop_ms'], g['n_pca_iter'],
            g['n_sampled'], g['n_none'], g['n_rough_rej'], g['n_accepted'],
            f.get('n_accepted_in_bounds', 0),
            len(self.known_areas), n_conf, total_ms,
            f['pre_ms'], max(0.0, total_ms - f['pre_ms'] - f['downsample_ms'] - f['coarse_ms'] - f['pca_ms'])])
        self.timing_csv_file.flush()

    def _process_cloud(self, msg: PointCloud2) -> None:
        try:
            transform = self.tf_buffer.lookup_transform(
                self.world_frame, msg.header.frame_id, msg.header.stamp)
        except (LookupException, ExtrapolationException) as e:
            self.get_logger().warn(f'TF nao disponivel ainda: {e}', throttle_duration_sec=2.0)
            return

        points_sensor = self._pointcloud2_to_numpy(msg)
        if points_sensor.shape[0] == 0:
            return
        self._frame['n_raw'] = int(points_sensor.shape[0])

        points_world = self._apply_transform(points_sensor, transform)

        # --- Filtro de sanidade: remove pontos NaN/Inf ou absurdamente distantes ---
        valid_mask = np.all(np.isfinite(points_world), axis=1)
        LIMITE_RAZOAVEL_M = 200.0
        valid_mask &= np.all(np.abs(points_world) < LIMITE_RAZOAVEL_M, axis=1)

        if not np.all(valid_mask):
            n_removidos = (~valid_mask).sum()
            self.get_logger().warn(
                f'{n_removidos} pontos invalidos/absurdos removidos antes do voxel',
                throttle_duration_sec=2.0)
            points_world = points_world[valid_mask]

        if points_world.shape[0] == 0:
            return

        pcd = o3d.geometry.PointCloud()
        pcd.points = o3d.utility.Vector3dVector(points_world)

        self._frame['pre_ms'] = (time.perf_counter() - self._t_cb) * 1000.0  # TF + conversao + transformacao + filtro de validade

        # 1. Voxel Grid downsampling
        # pcd_down = pcd.voxel_down_sample(voxel_size=self.voxel_size)
        t0 = time.perf_counter()
        pcd_down = pcd.voxel_down_sample(voxel_size=self.voxel_size)
        downsample_time_ms = (time.perf_counter() - t0) * 1000.0
        points_down = np.asarray(pcd_down.points)
        self._frame['downsample_ms'] = downsample_time_ms
        self._frame['n_voxel'] = int(points_down.shape[0])
        if points_down.shape[0] < 3:
            return

        # 2. Grid-map 2D coarse
        t0 = time.perf_counter()
        coarse_mask = self._grid_coarse_filter(points_down)
        points_coarse = points_down[coarse_mask]
        self._frame['coarse_ms'] = (time.perf_counter() - t0) * 1000.0
        self._frame['n_coarse'] = int(points_coarse.shape[0])

        self.get_logger().info(
            f'{points_down.shape[0]} pontos apos voxel -> '
            f'{points_coarse.shape[0]} sobrevivem ao filtro coarse (grid {self.grid_cell_size}m, '
            f'altura max {self.grid_max_height_range}m)',
            throttle_duration_sec=2.0)

        if points_coarse.shape[0] < 3:
            return

        # 3. Raio expansivel (Algorithm 1, Loureiro et al. 2021)
        # candidates = self._grow_candidates(points_coarse)
        t0 = time.perf_counter()
        candidates = self._grow_candidates(points_coarse)
        pca_time_ms = (time.perf_counter() - t0) * 1000.0
        self._frame['pca_ms'] = pca_time_ms   # a linha do CSV e gravada em cloud_callback

        # Filtro de limites do cenario
        if candidates:
            n_antes = len(candidates)
            candidates = [c for c in candidates
                          if abs(c['center'][0]) <= self.limite_cenario
                          and abs(c['center'][1]) <= self.limite_cenario]
            n_descartados = n_antes - len(candidates)
            if n_descartados > 0:
                self.get_logger().warn(
                    f'{n_descartados} candidatos descartados por estarem fora '
                    f'do cenario de teste (limite ±{self.limite_cenario}m)',
                    throttle_duration_sec=5.0)

        self._frame['n_accepted_in_bounds'] = len(candidates)

        if candidates:
            radii = [c['radius'] for c in candidates]
            angles = [c['inclination_deg'] for c in candidates]
            self.get_logger().info(
                f'{len(candidates)}/{self.n_search_points} candidatos validos | '
                f'raio min/media/max: {min(radii):.2f}/{np.mean(radii):.2f}/{max(radii):.2f}m | '
                f'inclinacao media: {np.mean(angles):.1f} graus',
                throttle_duration_sec=2.0)

            # Atualiza a memoria espacial de areas conhecidas
            for c in candidates:
                score = self._compute_spotgrade(c)
                self._update_known_areas(c, score, msg.header.stamp)

            if self.known_areas:
                MIN_CONFIRMATIONS = 10
                areas_confiaveis = {k: v for k, v in self.known_areas.items()
                                     if v['confirmations'] >= MIN_CONFIRMATIONS}
                pool = areas_confiaveis if areas_confiaveis else self.known_areas
                best_id = max(pool, key=lambda k: pool[k]['spotgrade'])
                best = self.known_areas[best_id]

                pt = PointStamped()
                pt.header.stamp = msg.header.stamp
                pt.header.frame_id = self.world_frame
                pt.point.x = float(best['center_earth'][0])
                pt.point.y = float(best['center_earth'][1])
                pt.point.z = float(best['center_earth'][2])
                self.best_pub.publish(pt)
                self.get_logger().info(
                    f'MELHOR AREA (id={best_id}, {len(self.known_areas)} conhecidas): '
                    f'({pt.point.x:.2f}, {pt.point.y:.2f}, {pt.point.z:.2f}) '
                    f'raio={best["radius"]:.2f}m score={best["spotgrade"]:.3f} '
                    f'confirmacoes={best["confirmations"]}',
                    throttle_duration_sec=2.0)

                marker = Marker()
                marker.header.stamp = msg.header.stamp
                marker.header.frame_id = self.world_frame
                marker.ns = 'best_landing_area'
                marker.id = 0
                marker.type = Marker.CYLINDER
                marker.action = Marker.ADD
                marker.pose.position.x = float(best['center_earth'][0])
                marker.pose.position.y = float(best['center_earth'][1])
                marker.pose.position.z = float(best['center_earth'][2])
                marker.pose.orientation.w = 1.0
                marker.scale.x = best['radius'] * 2.0
                marker.scale.y = best['radius'] * 2.0
                marker.scale.z = 0.05
                marker.color.r = 0.0
                marker.color.g = 0.3
                marker.color.b = 1.0
                marker.color.a = 0.5
                self.marker_pub.publish(marker)

                # Visualiza TODAS as areas com confirmacoes suficientes
                MIN_CONFIRMATIONS_VIZ = 10
                areas_viz = {k: v for k, v in self.known_areas.items()
                             if v['confirmations'] >= MIN_CONFIRMATIONS_VIZ}
                marker_array = MarkerArray()
                for area_id, area in areas_viz.items():
                    m = Marker()
                    m.header.stamp = msg.header.stamp
                    m.header.frame_id = self.world_frame
                    m.ns = 'known_areas'
                    m.id = area_id
                    m.type = Marker.CYLINDER
                    m.action = Marker.ADD
                    m.pose.position.x = float(area['center_earth'][0])
                    m.pose.position.y = float(area['center_earth'][1])
                    m.pose.position.z = float(area['center_earth'][2])
                    m.pose.orientation.w = 1.0
                    m.scale.x = area['radius'] * 2.0
                    m.scale.y = area['radius'] * 2.0
                    m.scale.z = 0.03
                    m.color.r = 1.0 - area['spotgrade']
                    m.color.g = area['spotgrade']
                    m.color.b = 0.0
                    m.color.a = 0.4
                    marker_array.markers.append(m)
                self.known_areas_pub.publish(marker_array)

                n_total = len(self.known_areas)
                n_confirmadas = len(areas_viz)
                self.get_logger().info(
                    f'[CALIBRACAO] voxel={self.voxel_size}m | total_areas={n_total} | '
                    f'areas_confirmadas(>=10)={n_confirmadas}',
                    throttle_duration_sec=3.0)

        else:
            self.get_logger().info('0 candidatos validos', throttle_duration_sec=2.0)

        candidate_points = (
            np.array([c['center'] for c in candidates]) if candidates else np.empty((0, 3))
        )

        header_world = Header()
        header_world.stamp = msg.header.stamp
        header_world.frame_id = self.world_frame
        self._publish_candidates(candidate_points, header_world)



    def _grid_coarse_filter(self, points: np.ndarray) -> np.ndarray:
        """
        Filtro coarse: projeta os pontos num grid 2D (X,Y) e descarta os que
        caem em celulas com variacao de altura (Z) acima do limite -- indica
        obstaculo/parede/vegetacao alta, nao uma superficie plana candidata.
        """
        cell = self.grid_cell_size
        cell_idx = np.floor(points[:, :2] / cell).astype(np.int64)

        # Agrupa por celula (chave unica combinando indices X,Y)
        keys = cell_idx[:, 0] * 1_000_000 + cell_idx[:, 1]
        unique_keys, inverse, counts = np.unique(keys, return_inverse=True, return_counts=True)

        z = points[:, 2]
        z_min = np.full(unique_keys.shape[0], np.inf)
        z_max = np.full(unique_keys.shape[0], -np.inf)
        np.minimum.at(z_min, inverse, z)
        np.maximum.at(z_max, inverse, z)

        height_range = z_max - z_min
        cell_ok = height_range <= self.grid_max_height_range

        return cell_ok[inverse]

    def _grow_candidates(self, points: np.ndarray) -> list:
        """
        Algorithm 1 (Loureiro et al. 2021): para n_search_points pontos
        aleatorios, cresce o raio de busca enquanto a inclinacao continuar
        dentro do limite. Retorna uma lista de candidatos, cada um com
        centro, raio final (tamanho da area plana), normal e rugosidade.
        """
        self._grow_stats = dict(kdtree_ms=0.0, pca_loop_ms=0.0, n_pca_iter=0,
                                n_sampled=0, n_none=0, n_rough_rej=0, n_accepted=0)
        t_kd = time.perf_counter()
        pcd = o3d.geometry.PointCloud()
        pcd.points = o3d.utility.Vector3dVector(points)
        kdtree = o3d.geometry.KDTreeFlann(pcd)
        kdtree_ms = (time.perf_counter() - t_kd) * 1000.0

        n = points.shape[0]
        if n == 0:
            return []

        t_loop = time.perf_counter()
        n_pca_iter = n_none = n_rough_rej = 0
        sample_idx = np.random.choice(n, size=min(self.n_search_points, n), replace=False)
        candidates = []

        for i in sample_idx:
            center = points[i]
            best = None  # (radius, normal, roughness)
            r = self.r_min

            # while r <= self.r_max:
            #     _, idx, _ = kdtree.search_radius_vector_3d(center, r)
            #     if len(idx) < self.n_min_points:
            #         break  # sem pontos suficientes nem nesse raio -- para de crescer
            while r <= self.r_max:
                _, idx, _ = kdtree.search_radius_vector_3d(center, r)

                area_circulo = np.pi * r * r
                min_pontos_necessarios = max(self.n_min_points, int(self.density_minima * area_circulo))

                if len(idx) < min_pontos_necessarios:
                    break  # densidade insuficiente nesse raio -- para de crescer, mantem ultimo 'best'

                n_pca_iter += 1

                neighborhood = points[np.asarray(idx)]
                centroid = neighborhood.mean(axis=0)
                centered = neighborhood - centroid
                cov = (centered.T @ centered) / centered.shape[0]
                eigvals, eigvecs = np.linalg.eigh(cov)
                normal = eigvecs[:, 0]
                if normal[2] < 0:
                    normal = -normal
                roughness = float(np.sqrt(max(eigvals[0], 0.0)))

                cos_angle = np.clip(abs(normal @ np.array([0.0, 0.0, 1.0])), -1.0, 1.0)
                angle_deg = float(np.degrees(np.arccos(cos_angle)))

                if angle_deg <= self.max_inclination_deg:
                    # continua plano nesse raio -- guarda como melhor valido, tenta crescer mais
                    best = (r, normal, roughness, angle_deg, centroid)
                    r += self.r_step
                else:
                    break  # estourou o limite -- para, mantem o ultimo 'best' valido

            # if best is not None:
            #     radius, normal, roughness, angle_deg = best
            #     if roughness <= self.max_roughness:
            #         candidates.append({
            #             'center': center,
            #             'radius': radius,
            #             'normal': normal,
            #             'inclination_deg': angle_deg,
            #             'roughness': roughness,
            #         })
            if best is not None:
                radius, normal, roughness, angle_deg, centroid_final = best
                # Log TODOS os candidatos (mesmo os rejeitados) para calibracao offline
                if self.debug_csv is not None:
                    self.debug_csv.writerow([
                        float(center[0]), float(center[1]), float(center[2]),
                        radius, angle_deg, roughness,
                        float(normal[0]), float(normal[1]), float(normal[2]),
                    ])
                    self.debug_csv_file.flush()

                if roughness <= self.max_roughness:
                    candidates.append({
                        #'center': center,
                        'center': centroid_final,
                        'radius': radius,
                        'normal': normal,
                        'inclination_deg': angle_deg,
                        'roughness': roughness,
                    })
                else:
                    n_rough_rej += 1
            else:
                n_none += 1   # falhou ja no raio inicial (densidade ou inclinacao)

        self._grow_stats = dict(
            kdtree_ms=kdtree_ms, pca_loop_ms=(time.perf_counter() - t_loop) * 1000.0,
            n_pca_iter=n_pca_iter, n_sampled=len(sample_idx), n_none=n_none,
            n_rough_rej=n_rough_rej, n_accepted=len(candidates))
        return candidates

    def _pose_callback(self, msg: PoseStamped) -> None:
        self.current_position = np.array([msg.pose.position.x, msg.pose.position.y])

    def _compute_spotgrade(self, candidate: dict) -> float:

        """
        Spotgrade (Eq. 6, Loureiro et al. 2021): score ponderado em [0,1].
        g_n normalizados em [0,20]; pesos sao decisao de projeto (o proprio
        Loureiro et al. nao publica os valores usados nos experimentos deles).
        """
        g1 = min(20.0, 20.0 * candidate['radius'] / self.r_max)  # raio maior = melhor
        g2 = np.clip(20.0 * (1.0 - candidate['inclination_deg'] / self.max_inclination_deg), 0.0, 20.0)
        g3 = np.clip(20.0 * (1.0 - candidate['roughness'] / self.max_roughness), 0.0, 20.0)
        #g4 = 0.0  # distancia ao UAV -- fora do escopo por enquanto (w_distance=0)


        if self.current_position is not None:
            dist = float(np.linalg.norm(candidate['center'][:2] - self.current_position))
            g4 = np.clip(20.0 * (1.0 - dist / self.d_max), 0.0, 20.0)
        else:
            # ainda nao recebemos nenhuma pose -- nao penaliza nem favorece
            g4 = 0.0
            self.get_logger().warn(
                'current_position ainda nao disponivel, g4 (distancia) = 0 nesse ciclo',
                throttle_duration_sec=5.0)

        w_sum = self.w_radius + self.w_inclination + self.w_roughness + self.w_distance
        if w_sum == 0.0:
            return 0.0

        score = (g1 * self.w_radius + g2 * self.w_inclination +
                 g3 * self.w_roughness + g4 * self.w_distance) / (20.0 * w_sum)
        return float(score)

    def _match_known_area(self, center_earth: np.ndarray) -> int:
        """Retorna o id da area conhecida mais proxima dentro de match_radius, ou None."""
        for area_id, area in self.known_areas.items():
            dist = np.linalg.norm(center_earth - area['center_earth'])
            if dist <= self.match_radius:
                return area_id
        return None

    # def _update_known_areas(self, candidate: dict, spotgrade: float, stamp) -> None:
    #     """
    #     Acumulacao espacial: se o candidato corresponde a uma area ja conhecida,
    #     atualiza (estrategia 'melhor observacao': so substitui se o novo score
    #     for maior). Caso contrario, registra como area nova.
    #     """
    #     center = candidate['center']
    #     matched_id = self._match_known_area(center)

    #     if matched_id is None:
    #         area_id = self._next_area_id
    #         self._next_area_id += 1
    #         self.known_areas[area_id] = {
    #             'center_earth': center,
    #             'radius': candidate['radius'],
    #             'inclination_deg': candidate['inclination_deg'],
    #             'roughness': candidate['roughness'],
    #             'spotgrade': spotgrade,
    #             'confirmations': 1,
    #             'last_seen_stamp': stamp,
    #         }
    #     else:
    #         area = self.known_areas[matched_id]
    #         area['confirmations'] += 1
    #         area['last_seen_stamp'] = stamp
    #         if spotgrade > area['spotgrade']:
    #             # melhor observacao supera a anterior -- substitui as metricas
    #             area['center_earth'] = center
    #             area['radius'] = candidate['radius']
    #             area['inclination_deg'] = candidate['inclination_deg']
    #             area['roughness'] = candidate['roughness']
    #             area['spotgrade'] = spotgrade

    def _update_known_areas(self, candidate: dict, spotgrade: float, stamp) -> None:
        center = candidate['center']
        matched_id = self._match_known_area(center)
        drone_x, drone_y = (self.current_position if self.current_position is not None else (None, None))

        if matched_id is None:
            area_id = self._next_area_id
            self._next_area_id += 1
            self.known_areas[area_id] = {
                'center_earth': center,
                'radius': candidate['radius'],
                'inclination_deg': candidate['inclination_deg'],
                'roughness': candidate['roughness'],
                'spotgrade': spotgrade,
                'confirmations': 1,
                'last_seen_stamp': stamp,
            }
            self._log_history(area_id, center, spotgrade, candidate, drone_x, drone_y, 1, True)
        else:
            area = self.known_areas[matched_id]
            area['confirmations'] += 1
            area['last_seen_stamp'] = stamp
            atualizou = spotgrade > area['spotgrade']
            if atualizou:
                area['center_earth'] = center
                area['radius'] = candidate['radius']
                area['inclination_deg'] = candidate['inclination_deg']
                area['roughness'] = candidate['roughness']
                area['spotgrade'] = spotgrade
            self._log_history(matched_id, center, spotgrade, candidate, drone_x, drone_y,
                            area['confirmations'], atualizou)


    def _log_history(self, area_id, center, spotgrade, candidate, drone_x, drone_y, confirmations, atualizou):
        if self.history_csv is None:
            return
        sim_time_s = time.time() - self.t_start
        self.history_csv.writerow([
            sim_time_s, area_id, float(center[0]), float(center[1]), spotgrade,
            candidate['radius'], candidate['inclination_deg'], candidate['roughness'],
            drone_x, drone_y, confirmations, atualizou
        ])
        self.history_csv_file.flush()


    def _apply_transform(self, points: np.ndarray, transform) -> np.ndarray:
        """Aplica manualmente a transformacao rigida (rotacao + translacao) do TF."""
        t = transform.transform.translation
        q = transform.transform.rotation

        # Quaternion (x,y,z,w) -> matriz de rotacao 3x3
        x, y, z, w = q.x, q.y, q.z, q.w
        R = np.array([
            [1 - 2*(y*y + z*z),     2*(x*y - z*w),         2*(x*z + y*w)],
            [    2*(x*y + z*w), 1 - 2*(x*x + z*z),         2*(y*z - x*w)],
            [    2*(x*z - y*w),     2*(y*z + x*w),     1 - 2*(x*x + y*y)],
        ])
        translation = np.array([t.x, t.y, t.z])

        return points @ R.T + translation

    def _pointcloud2_to_numpy(self, msg: PointCloud2) -> np.ndarray:
        # points = pc2.read_points_numpy(msg, field_names=('x', 'y', 'z'), skip_nans=True)
        # return np.asarray(points, dtype=np.float64)
        # read_points (sem _numpy) retorna array estruturado -- funciona mesmo
        # quando a nuvem tem campos com tipos diferentes (ex: intensity, ring),
        # que read_points_numpy rejeita.
        structured = pc2.read_points(msg, field_names=('x', 'y', 'z'), skip_nans=True)
        if structured.size == 0:
            return np.empty((0, 3), dtype=np.float64)
        points = np.column_stack([structured['x'], structured['y'], structured['z']])
        return points.astype(np.float64)

    def _publish_candidates(self, points: np.ndarray, header: Header) -> None:
        fields = [
            PointField(name='x', offset=0, datatype=PointField.FLOAT32, count=1),
            PointField(name='y', offset=4, datatype=PointField.FLOAT32, count=1),
            PointField(name='z', offset=8, datatype=PointField.FLOAT32, count=1),
        ]
        cloud_msg = pc2.create_cloud(header, fields, points.astype(np.float32))
        self.pub.publish(cloud_msg)

    def _publish_ground_truth_zones(self) -> None:
        """Publica o contorno das zonas planas conhecidas (ground truth), fixo."""
        marker_array = MarkerArray()
        for i, zone in enumerate(self.ground_truth_zones):
            cx, cy = zone['center']
            sx, sy = zone['size']
            half_x, half_y = sx / 2.0, sy / 2.0
            cor_r, cor_g, cor_b = zone.get('color', (0.0, 1.0, 0.0)) 

            marker = Marker()
            marker.header.stamp = self.get_clock().now().to_msg()
            marker.header.frame_id = self.world_frame
            marker.ns = 'ground_truth_zones'
            marker.id = i
            marker.type = Marker.LINE_STRIP
            marker.action = Marker.ADD
            marker.pose.orientation.w = 1.0
            marker.scale.x = 0.05  # espessura da linha

            # Contorno do retangulo (5 pontos, fecha o loop)
            corners = [
                (cx - half_x, cy - half_y, 0.05),
                (cx + half_x, cy - half_y, 0.05),
                (cx + half_x, cy + half_y, 0.05),
                (cx - half_x, cy + half_y, 0.05),
                (cx - half_x, cy - half_y, 0.05),
            ]
            for x, y, z in corners:
                p = Point()
                p.x, p.y, p.z = x, y, z
                marker.points.append(p)

            marker.color.r = cor_r
            marker.color.g = cor_g
            marker.color.b = cor_b
            marker.color.a = 1.0
            marker_array.markers.append(marker)

        self.gt_marker_pub.publish(marker_array)


    def _reset_callback(self, request, response):
        """Limpa a memoria espacial -- chamado pela missao ao iniciar a trajetoria de busca."""
        n_antes = len(self.known_areas)
        self.known_areas.clear()
        self._next_area_id = 0
        self.t_reset = time.time()   # t_since_reset_s do CSV de timing comeca aqui
        self.get_logger().info(f'known_areas resetado ({n_antes} areas descartadas)')
        response.success = True
        response.message = f'{n_antes} areas descartadas'
        return response

    def _dump_known_areas(self, path: str) -> None:
        """Salva snapshot completo do known_areas em JSON, para analise offline."""
        import json
        data = []
        for area_id, area in self.known_areas.items():
            data.append({
                'id': area_id,
                'x': float(area['center_earth'][0]),
                'y': float(area['center_earth'][1]),
                'z': float(area['center_earth'][2]),
                'radius': area['radius'],
                'inclination_deg': area['inclination_deg'],
                'roughness': area['roughness'],
                'spotgrade': area['spotgrade'],
                'confirmations': area['confirmations'],
            })
        with open(path, 'w') as f:
            json.dump(data, f, indent=2)
        self.get_logger().info(f'known_areas salvo em {path} ({len(data)} areas)')


def main(args=None):
    rclpy.init(args=args)
    node = CandidateGenerationNode()
    now = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node._dump_known_areas(f'/tmp/known_areas_final_{now}.json')
        node.destroy_node()
        rclpy.shutdown()


if __name__ == '__main__':
    main()