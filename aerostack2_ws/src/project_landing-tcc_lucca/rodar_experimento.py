#!/usr/bin/env python3
"""
rodar_experimento.py -- bateria de medicao de tempo do pipeline (modo A: processamento por quadro).

Para cada configuracao (n_search_points, r_max) e repeticao: sobe candidate_generation.py com os
parametros e um CSV de timing, roda missao_hipotrocoide_pi.py, para o no com Ctrl+C (SIGINT) e guarda
tudo em <saida>/<config>_rep<k>/ (timing.csv, history_areas.csv, logs, trajetoria, meta.json).

Pre-requisitos (dentro do container):
  - `source ~/aerostack2_ws/install/setup.bash` feito neste shell
  - simulacao ja de pe (./launch_sim_simples.bash) e o drone no chao
  - nenhum candidate_generation.py rodando em outro terminal
Rode a partir da pasta do projeto:
  python3 rodar_experimento.py --reps 1 --configs n50_r0.8      # teste de ponta a ponta (~5 min)
  python3 rodar_experimento.py                                   # bateria completa: 8 configs x 3 reps
  python3 rodar_experimento.py --resume resultados_timing/<pasta>  # retoma, pulando rodadas ja ok
"""
import argparse, glob, json, os, platform, re, shutil, signal, subprocess, sys, time
from datetime import datetime

CONFIGS = {  # nome: (n_search_points, r_max)
    'n10_r0.8': (10, 0.8), 'n20_r0.8': (20, 0.8), 'n30_r0.8': (30, 0.8),
    'n50_r0.8': (50, 0.8), 'n100_r0.8': (100, 0.8),
    'n50_r1': (50, 1.0), 'n50_r2': (50, 2.0), 'n50_r3': (50, 3.0),
    # opcionais (linha r=3 da Tabela 3 do artigo): so com --configs
    'n10_r3': (10, 3.0), 'n20_r3': (20, 3.0), 'n30_r3': (30, 3.0), 'n100_r3': (100, 3.0),
}
PADRAO = ['n10_r0.8', 'n20_r0.8', 'n30_r0.8', 'n50_r0.8', 'n100_r0.8', 'n50_r1', 'n50_r2', 'n50_r3']
SEED_BASE = 42  # repeticao k usa a semente SEED_BASE + k - 1


def git_info():
    try:
        h = subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], capture_output=True, text=True, timeout=10).stdout.strip()
        d = subprocess.run(['git', 'status', '--porcelain', 'candidate_generation.py'], capture_output=True, text=True, timeout=10).stdout.strip()
        return f'{h}{" (candidate_generation.py modificado)" if d else ""}' or 'desconhecido'
    except Exception:
        return 'desconhecido'


def sistema():
    """Memoria disponivel, swap em uso e carga da maquina (de /proc), em MB."""
    try:
        mi = {l.split(':')[0]: int(l.split()[1]) for l in open('/proc/meminfo')}
        return dict(mem_disp_mb=round(mi['MemAvailable'] / 1024), swap_usado_mb=round((mi['SwapTotal'] - mi['SwapFree']) / 1024),
                    load1=float(open('/proc/loadavg').read().split()[0]))
    except (OSError, KeyError, ValueError):
        return dict(mem_disp_mb=-1, swap_usado_mb=-1, load1=-1)


def valida_voo(tcsv):
    """Confere se o drone realmente fez a varredura (a missao pode terminar 'ok' com o drone no chao)."""
    import csv
    try:
        rows = list(csv.DictReader(open(tcsv)))
        xs = [float(r['drone_x']) for r in rows if r['drone_x'] not in ('', 'nan')]
        ys = [float(r['drone_y']) for r in rows if r['drone_y'] not in ('', 'nan')]
    except (OSError, KeyError, ValueError):
        return True, ''      # sem as colunas de posicao: nao da para validar
    if not xs or not ys:
        return False, 'sem posicao do drone no CSV'
    sx, sy = max(xs) - min(xs), max(ys) - min(ys)
    if sx < 8.0 or sy < 8.0:  # a hipotrocoide cobre ~11 m em x e em y
        return False, f'drone nao fez a varredura (x {min(xs):.1f}..{max(xs):.1f}, y {min(ys):.1f}..{max(ys):.1f})'
    return True, ''


def _sh(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None


def reiniciar_sim(a, out):
    """Reinicia a simulacao do zero. NAO usa limpar_tudo.bash: ele faz `tmux kill-server`, o que mataria
    a propria sessao `bateria` onde este script roda. Aqui so a sessao da simulacao e os processos dela morrem."""
    log = open(os.path.join(out, 'sim_restart.log'), 'a')
    log.write(f'\n=== reinicio {datetime.now().isoformat(timespec="seconds")} ===\n')
    _sh(['tmux', 'kill-session', '-t', a.sim_session])
    for pat in ('ros2 launch', 'install/as2_', 'gz sim', 'gz-sim', 'ruby.*gz', 'ros_gz_bridge',
                'parameter_bridge', 'static_transform_publisher', 'MicroXRCEAgent', 'bin/px4'):
        _sh(['pkill', '-9', '-f', pat])
    time.sleep(4)
    sobra = _sh(['pgrep', '-f', 'gz sim'])
    if sobra and sobra.stdout.strip():
        log.write('AVISO: ainda ha processo gz sim vivo\n')
    subprocess.Popen(['bash', a.sim_launch], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                     start_new_session=True)
    t0 = time.time()
    topico = f'/{a.drone}/platform/info'
    while time.time() - t0 < a.espera_sim:
        time.sleep(5)
        r = _sh(['ros2', 'topic', 'echo', '--once', '--no-daemon', topico])
        if r and r.returncode == 0 and re.search(r'state:\s*-?\d+', r.stdout):
            m = re.search(r'state:\s*(-?\d+)', r.stdout)
            log.write(f'plataforma publicando (state={m.group(1)}) apos {time.time() - t0:.0f} s\n')
            break
    else:
        log.write('plataforma NAO apareceu a tempo\n')
        log.close()
        return False
    time.sleep(a.apos_sim)      # deixa behaviors e controlador subirem
    p = _sh(['pgrep', '-f', 'takeoff_behavior_node'])
    if not (p and p.stdout.strip()):
        log.write('AVISO: takeoff_behavior_node nao encontrado; esperando mais 30 s\n')
        time.sleep(30)
    log.close()
    return True


def stop_node(proc):
    if proc.poll() is not None:
        return
    proc.send_signal(signal.SIGINT)   # o no trata KeyboardInterrupt: fecha CSV e salva known_areas
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def run_one(name, n, r, rep, out, a):
    run_dir = os.path.join(out, f'{name}_rep{rep}')
    meta_path = os.path.join(run_dir, 'meta.json')
    if os.path.exists(meta_path) and json.load(open(meta_path)).get('status') == 'ok' \
            and valida_voo(os.path.join(run_dir, 'timing.csv'))[0]:
        print(f'[pula] {run_dir} (ja ok)')
        return 'ok'
    seed = SEED_BASE + rep - 1
    abs_dir = os.path.abspath(run_dir)
    node_cmd = [a.python, a.node, '--ros-args',
                '-p', f'n_search_points:={n}', '-p', f'r_max:={r}', '-p', f'random_seed:={seed}',
                '-p', f'limite_cenario:={a.limite_cenario}',
                '-p', f'timing_csv_path:={abs_dir}/timing.csv',
                '-p', f'history_csv_path:={abs_dir}/history_areas.csv']
    mission_cmd = [a.python, a.mission]
    if a.dry_run:
        print('[dry-run]', name, 'rep', rep, '\n   no:     ', ' '.join(node_cmd), '\n   missao: ', ' '.join(mission_cmd))
        return 'dry'
    os.makedirs(run_dir, exist_ok=True)
    if a.reiniciar_sim:
        print('   reiniciando a simulacao (~1-2 min)...')
        t_sim = time.time()
        if not (reiniciar_sim(a, out) or reiniciar_sim(a, out)):     # ate 2 tentativas
            json.dump(dict(config=name, rep=rep, status='sim_nao_subiu', fim=datetime.now().isoformat(timespec='seconds')),
                      open(meta_path, 'w'), indent=2)
            print(f'[sim_nao_subiu] {name} rep{rep}: veja {out}/sim_restart.log')
            return 'sim_nao_subiu'
        sim_s = round(time.time() - t_sim, 1)
    else:
        sim_s = 0.0
    sis0 = sistema()
    if sis0['swap_usado_mb'] > a.max_swap_mb or 0 <= sis0['mem_disp_mb'] < a.min_mem_mb:
        print(f'   AVISO: maquina sob pressao de memoria (disponivel {sis0["mem_disp_mb"]} MB, swap em uso {sis0["swap_usado_mb"]} MB); '
              'os tempos desta rodada podem estar inflados.')
    meta = dict(config=name, n_search_points=n, r_max=r, rep=rep, random_seed=seed, sistema_inicio=sis0,
                aviso_memoria=bool(sis0['swap_usado_mb'] > a.max_swap_mb or 0 <= sis0['mem_disp_mb'] < a.min_mem_mb),
                inicio=datetime.now().isoformat(timespec='seconds'), git=git_info(),
                host=platform.node(), cpus=os.cpu_count(), limite_cenario=a.limite_cenario, reinicio_sim_s=sim_s, node_cmd=node_cmd, mission_cmd=mission_cmd)
    t0 = time.time()
    status = 'ok'
    nodelog = open(os.path.join(run_dir, 'node.log'), 'w')
    mlog = open(os.path.join(run_dir, 'mission.log'), 'w')
    node = subprocess.Popen(node_cmd, stdout=nodelog, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        time.sleep(a.settle)
        if node.poll() is not None:
            status = 'node_morreu_ao_subir'
        else:
            try:
                m = subprocess.run(mission_cmd, stdout=mlog, stderr=subprocess.STDOUT, timeout=a.mission_timeout)
                meta['mission_returncode'] = m.returncode
                if m.returncode != 0:
                    status = 'mission_falhou'
            except subprocess.TimeoutExpired:
                status = 'timeout_missao'
            if status == 'ok' and node.poll() is not None:
                status = 'node_morreu_durante'
    finally:
        stop_node(node)
        nodelog.close()
        mlog.close()
    meta['duracao_s'] = round(time.time() - t0, 1)
    meta['sistema_fim'] = sistema()
    # guarda o que a missao e o no geraram nesta rodada
    for pat in ('trajetoria_hipotrocoide_*.csv', 'trajetoria_hipotrocoide_*.png'):
        for f in glob.glob(pat):
            if os.path.getmtime(f) >= t0:
                shutil.move(f, os.path.join(run_dir, os.path.basename(f)))
    for f in ['pouso_info.json'] + glob.glob('/tmp/known_areas_final_*.json'):
        if os.path.exists(f) and os.path.getmtime(f) >= t0:
            shutil.copy(f, os.path.join(run_dir, os.path.basename(f)))
    tcsv = os.path.join(run_dir, 'timing.csv')
    meta['n_linhas_timing'] = (sum(1 for _ in open(tcsv)) - 1) if os.path.exists(tcsv) else 0
    if status == 'ok' and meta['n_linhas_timing'] < 100:
        status = 'poucos_dados'
    if status == 'ok':
        voou, motivo = valida_voo(tcsv)
        if not voou:
            status = 'drone_nao_voou'
            meta['motivo'] = motivo
    meta['status'] = status
    meta['fim'] = datetime.now().isoformat(timespec='seconds')
    json.dump(meta, open(meta_path, 'w'), indent=2, ensure_ascii=False)
    print(f'[{status}] {name} rep{rep}: {meta["n_linhas_timing"]} quadros em {meta["duracao_s"]} s')
    return status


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--configs', nargs='+', default=PADRAO, choices=list(CONFIGS), help='configuracoes (padrao: as 8 da bateria)')
    ap.add_argument('--reps', type=int, default=3)
    ap.add_argument('--out', default=None, help='pasta de saida (padrao: resultados_timing/<data-hora>)')
    ap.add_argument('--resume', default=None, help='retoma uma pasta existente (pula rodadas com status ok)')
    ap.add_argument('--node', default='candidate_generation.py')
    ap.add_argument('--mission', default='missao_hipotrocoide_pi.py')
    ap.add_argument('--python', default=sys.executable)
    ap.add_argument('--limite-cenario', type=float, default=12.0, help='parametro limite_cenario do no (mundo realista vai ate ~10 m)')
    ap.add_argument('--nao-reiniciar-sim', dest='reiniciar_sim', action='store_false',
                    help='NAO reinicia a simulacao entre as rodadas (padrao: reinicia, porque a 2a decolagem seguida falha)')
    ap.add_argument('--sim-launch', default='launch_sim_simples.bash')
    ap.add_argument('--sim-session', default='x500_px4', help='nome da sessao tmux da simulacao')
    ap.add_argument('--drone', default='x500_px4')
    ap.add_argument('--espera-sim', type=float, default=150.0, help='segundos esperando a plataforma publicar apos o launch')
    ap.add_argument('--apos-sim', type=float, default=20.0, help='segundos de folga depois que a plataforma aparece')
    ap.add_argument('--max-swap-mb', type=float, default=1000.0, help='acima disso de swap em uso, a bateria nao comeca (ver --ignorar-memoria)')
    ap.add_argument('--min-mem-mb', type=float, default=3000.0, help='abaixo disso de memoria disponivel, a bateria nao comeca')
    ap.add_argument('--ignorar-memoria', action='store_true', help='comeca mesmo com a maquina sob pressao de memoria')
    ap.add_argument('--settle', type=float, default=4.0, help='segundos de espera apos subir o no')
    ap.add_argument('--pause', type=float, default=8.0, help='segundos de pausa entre rodadas')
    ap.add_argument('--mission-timeout', type=float, default=480.0)
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args()

    out = a.resume or a.out or os.path.join('resultados_timing', datetime.now().strftime('%Y-%m-%d_%H-%M'))
    if not a.dry_run:
        os.makedirs(out, exist_ok=True)
    plano = [(name, rep) for rep in range(1, a.reps + 1) for name in a.configs]  # reps no laco externo: deriva termica atinge todas
    print(f'Saida: {out} | {len(plano)} rodadas ({len(a.configs)} configs x {a.reps} reps)')
    s0 = sistema()
    print(f'Maquina agora: memoria disponivel {s0["mem_disp_mb"]} MB, swap em uso {s0["swap_usado_mb"]} MB, load {s0["load1"]}')
    if not a.dry_run and not a.ignorar_memoria and (s0['swap_usado_mb'] > a.max_swap_mb or 0 <= s0['mem_disp_mb'] < a.min_mem_mb):
        print('\nPARADO: a maquina esta sob pressao de memoria (swap alto ou pouca memoria livre). Rodando assim, os tempos saem inflados\n'
              'e a simulacao pode travar. Feche navegador/VS Code e libere o swap (ver instrucoes), ou force com --ignorar-memoria.')
        sys.exit(2)
    resultados = []
    t_ini = time.time()
    try:
        for i, (name, rep) in enumerate(plano, 1):
            n, r = CONFIGS[name]
            print(f'--- rodada {i}/{len(plano)}: {name} (n={n}, r_max={r}) rep {rep} ---')
            st = run_one(name, n, r, rep, out, a)
            resultados.append((name, rep, st))
            if st not in ('dry', 'ok') or (i < len(plano) and not a.dry_run):
                time.sleep(a.pause)
            if st not in ('dry', 'ok'):
                print('   ATENCAO: rodada com problema; confira node.log e mission.log dela.')
            feitas = i
            if not a.dry_run and feitas:
                resta = (time.time() - t_ini) / feitas * (len(plano) - feitas)
                print(f'   decorrido {(time.time() - t_ini) / 60:.0f} min, faltam ~{resta / 60:.0f} min')
    except KeyboardInterrupt:
        print('\nInterrompido. Para retomar: --resume', out)
    print('\nResumo:')
    for name, rep, st in resultados:
        print(f'  {name:10s} rep{rep}: {st}')
    sys.exit(0 if all(s in ('ok', 'dry') for _, _, s in resultados) else 1)


if __name__ == '__main__':
    main()