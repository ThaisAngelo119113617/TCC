#!/usr/bin/env python3
"""
analisar_timing.py -- extrai os resultados de tempo (estilo Fig. 7 e Tabela 3 de Loureiro et al., 2021)
das rodadas geradas por rodar_experimento.py.

Uso (na pasta do projeto, onde ficam as pastas de rodadas):
    python3 analisar_timing.py teste_2rodadas
    python3 analisar_timing.py resultados_timing/2026-10-30_15-20 --saida analise_bateria

Para cada rodada (pasta com timing.csv e meta.json): acha o inicio da varredura (primeiro quadro com o drone a
menos de --raio-inicio m do ponto inicial da hipotrocoide, (6, 0)), alinha o tempo a esse instante e calcula
estatisticas em duas janelas: --janela (padrao 90 s, como o eixo da Fig. 7 do artigo) e --varredura (padrao 180 s,
a hipotrocoide inteira).
Saidas em --saida: resumo_por_rodada.csv, tabela3_estilo_loureiro.csv, comparacao_artigo.csv (quando ha raio 3 m),
fig7_estilo_artigo.png, decomposicao_quadro.png, pca_vs_n_e_r.png, e um resumo impresso no terminal.
"""
import argparse, csv, glob, json, math, os
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

METRICAS = ['downsample_time_ms', 'coarse_ms', 'kdtree_ms', 'pca_loop_ms', 'pca_time_ms', 'pre_ms', 'post_ms', 'frame_total_ms']
# Tabela 3 do artigo (Ambiente I): (n, r_max) -> (downsample ms, PCA ms, rejeitados, aceitos, escolhidos)
PAPER = {(10, 3): (20.54, 84.73, 184, 146, 27), (20, 3): (19.07, 408.00, 495, 65, 41),
         (30, 3): (19.55, 556.93, 754, 116, 54), (50, 3): (20.00, 898.35, 1197, 203, 56),
         (100, 3): (19.621, 1674.37, 2499, 401, 70), (10, 4): (21.50, 400.96, 36, 244, 62),
         (10, 5): (23.18, 802.21, 35, 245, 82), (10, 10): (22.14, 4583.9, 24, 156, 7)}


def fl(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return float('nan')


def carregar(run_dir):
    tcsv = os.path.join(run_dir, 'timing.csv')
    if not os.path.exists(tcsv):
        return None
    meta = json.load(open(os.path.join(run_dir, 'meta.json'))) if os.path.exists(os.path.join(run_dir, 'meta.json')) else {}
    rows = list(csv.DictReader(open(tcsv)))
    if len(rows) < 10:
        return None
    cols = {k: np.array([fl(r[k]) for r in rows]) for k in rows[0]}
    return meta, cols


def alinhar(cols, sx, sy, raio):
    d = np.hypot(cols['drone_x'] - sx, cols['drone_y'] - sy)
    cand = np.where((cols['t_since_reset_s'] > 3) & (d < raio))[0]
    if len(cand):
        i0, aviso = cand[0], ''
    else:
        i0 = int(np.searchsorted(cols['t_since_reset_s'], 15))
        aviso = 'inicio da varredura NAO detectado (usei t_since_reset > 15 s)'
    return cols['sim_time_s'] - cols['sim_time_s'][min(i0, len(cols['sim_time_s']) - 1)], aviso


def stats(cols, mask, n_search):
    n = int(mask.sum())
    o = {'n_quadros': n}
    if n < 3:
        return o
    ts = cols['sim_time_s'][mask]
    o['taxa_hz'] = (n - 1) / (ts[-1] - ts[0])
    for m in METRICAS:
        if m in cols:
            a = cols[m][mask]
            o[m + '_mean'], o[m + '_sd'], o[m + '_p95'] = a.mean(), a.std(ddof=1), np.percentile(a, 95)
    o['n_voxel_mean'] = cols['n_voxel'][mask].mean()
    o['n_coarse_mean'] = cols['n_coarse'][mask].mean()
    o['frac_removida_grade'] = 1.0 - cols['n_coarse'][mask].sum() / max(cols['n_voxel'][mask].sum(), 1)
    o['n_pca_iter_mean'] = cols['n_pca_iter'][mask].mean()
    o['sorteados'] = cols['n_sampled'][mask].sum()
    o['rejeitados'] = cols['n_none'][mask].sum() + cols['n_rough_rej'][mask].sum()
    o['aceitos'] = cols['n_accepted'][mask].sum()
    o['taxa_aceitacao'] = o['aceitos'] / max(o['sorteados'], 1)
    o['n_known_fim'] = cols['n_known'][mask][-1]
    o['n_confirmed_fim'] = cols['n_confirmed'][mask][-1]
    o['ms_por_ponto'] = o['pca_time_ms_mean'] / max(n_search, 1)
    o['ciclo_ms'] = 1000.0 / o['taxa_hz']
    o['fora_callback_ms'] = o['ciclo_ms'] - o['frame_total_ms_mean']
    return o


def agrega(valores):
    v = np.array([x for x in valores if x is not None and not (isinstance(x, float) and math.isnan(x))], dtype=float)
    if len(v) == 0:
        return float('nan'), float('nan')
    return v.mean(), (v.std(ddof=1) if len(v) > 1 else float('nan'))


def fmt(x, d=1):
    return 'nan' if x is None or (isinstance(x, float) and math.isnan(x)) else f'{x:.{d}f}'


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('pasta')
    ap.add_argument('--saida', default=None)
    ap.add_argument('--janela', type=float, default=90.0)
    ap.add_argument('--varredura', type=float, default=180.0)
    ap.add_argument('--start-xy', type=float, nargs=2, default=[6.0, 0.0])
    ap.add_argument('--raio-inicio', type=float, default=0.7)
    a = ap.parse_args()
    saida = a.saida or os.path.join(a.pasta, 'analise')
    os.makedirs(saida, exist_ok=True)

    runs, pulados = [], []
    for d in sorted(glob.glob(os.path.join(a.pasta, '*_rep*'))):
        r = carregar(d)
        if r is None:
            pulados.append((d, 'sem timing.csv utilizavel')); continue
        meta, cols = r
        if meta.get('status', 'ok') != 'ok':
            pulados.append((d, f'status {meta.get("status")}')); continue
        nome = os.path.basename(d)
        n = int(meta.get('n_search_points', cols['n_search_points'][0]))
        rmax = float(meta.get('r_max', cols['r_max'][0]))
        rep = int(meta.get('rep', nome.rsplit('_rep', 1)[-1]))
        trel, aviso = alinhar(cols, a.start_xy[0], a.start_xy[1], a.raio_inicio)
        sis = meta.get('sistema_inicio', {})
        runs.append(dict(dir=d, nome=nome, config=nome.rsplit('_rep', 1)[0], n=n, r=rmax, rep=rep,
                         swap_mb=sis.get('swap_usado_mb', ''), mem_mb=sis.get('mem_disp_mb', ''), aviso_mem=bool(meta.get('aviso_memoria', False)),
                         cols=cols, trel=trel, aviso=aviso,
                         w90=stats(cols, (trel >= 0) & (trel <= a.janela), n),
                         wfull=stats(cols, (trel >= 0) & (trel <= a.varredura), n)))
    if not runs:
        print('Nenhuma rodada valida em', a.pasta, pulados); return

    # ---- por rodada
    chaves = ['n_quadros', 'taxa_hz'] + [m + s for m in METRICAS for s in ('_mean', '_sd', '_p95')] + \
             ['n_voxel_mean', 'n_coarse_mean', 'frac_removida_grade', 'n_pca_iter_mean', 'sorteados', 'rejeitados',
              'aceitos', 'taxa_aceitacao', 'n_known_fim', 'n_confirmed_fim', 'ms_por_ponto', 'ciclo_ms', 'fora_callback_ms']
    with open(os.path.join(saida, 'resumo_por_rodada.csv'), 'w', newline='') as fcsv:
        w = csv.writer(fcsv)
        w.writerow(['rodada', 'config', 'n', 'r_max', 'rep', 'janela'] + chaves + ['swap_mb_inicio', 'mem_disp_mb_inicio', 'aviso_memoria'])
        for r in runs:
            for jn, key in ((f'{a.janela:g}s', 'w90'), (f'{a.varredura:g}s', 'wfull')):
                w.writerow([r['nome'], r['config'], r['n'], r['r'], r['rep'], jn] + [r[key].get(k, '') for k in chaves] + [r['swap_mb'], r['mem_mb'], r['aviso_mem']])

    # ---- por configuracao (media e desvio entre repeticoes)
    cfgs = {}
    for r in runs:
        cfgs.setdefault((r['r'], r['n']), []).append(r)
    linhas = []
    with open(os.path.join(saida, 'tabela3_estilo_loureiro.csv'), 'w', newline='') as fcsv:
        w = csv.writer(fcsv)
        w.writerow(['n', 'r_max', 'janela', 'repeticoes', 'quadros_medios', 'downsample_ms', 'downsample_sd', 'pca_ms', 'pca_sd',
                    'pca_p95_ms', 'quadro_total_ms', 'rejeitados', 'aceitos', 'taxa_aceitacao', 'areas_conhecidas_fim',
                    'areas_confirmadas_fim', 'ms_por_ponto', 'taxa_hz'])
        for (rmax, n), rs in sorted(cfgs.items()):
            for jn, key in ((f'{a.janela:g}s', 'w90'), (f'{a.varredura:g}s', 'wfull')):
                g = lambda k: [x[key].get(k) for x in rs]
                ds, dsd = agrega(g('downsample_time_ms_mean')); pc, pcsd = agrega(g('pca_time_ms_mean'))
                row = [n, rmax, jn, len(rs), agrega(g('n_quadros'))[0], ds, dsd, pc, pcsd, agrega(g('pca_time_ms_p95'))[0],
                       agrega(g('frame_total_ms_mean'))[0], agrega(g('rejeitados'))[0], agrega(g('aceitos'))[0],
                       agrega(g('taxa_aceitacao'))[0], agrega(g('n_known_fim'))[0], agrega(g('n_confirmed_fim'))[0],
                       agrega(g('ms_por_ponto'))[0], agrega(g('taxa_hz'))[0]]
                w.writerow([f'{v:.3f}' if isinstance(v, float) else v for v in row])
                linhas.append((jn, row))

    # ---- comparacao com o artigo (so onde ha raio 3 m coincidente)
    comp = [(k, rs) for k, rs in cfgs.items() if (k[1], k[0]) in PAPER or (int(k[1]), int(k[0])) in PAPER]
    if comp:
        with open(os.path.join(saida, 'comparacao_artigo.csv'), 'w', newline='') as fcsv:
            w = csv.writer(fcsv)
            w.writerow(['n', 'r_max', 'fonte', 'downsample_ms', 'pca_ms', 'rejeitados', 'aceitos', 'escolhidos'])
            for (rmax, n), rs in sorted(comp):
                p = PAPER.get((n, int(rmax)))
                if not p:
                    continue
                w.writerow([n, rmax, 'artigo (Tab. 3)'] + list(p))
                key = 'wfull'
                g = lambda k: agrega([x[key].get(k) for x in rs])[0]
                w.writerow([n, rmax, 'este trabalho (varredura inteira)', f'{g("downsample_time_ms_mean"):.1f}',
                            f'{g("pca_time_ms_mean"):.1f}', f'{g("rejeitados"):.0f}', f'{g("aceitos"):.0f}', f'{g("n_confirmed_fim"):.0f}'])

    # ---- figura estilo Fig. 7 (uma curva por configuracao, repeticao 1)
    primeiras = sorted([r for r in runs if r['rep'] == min(x['rep'] for x in runs if x['config'] == r['config'])],
                       key=lambda r: (r['r'], r['n']))
    nc = 2 if len(primeiras) > 1 else 1
    nr = math.ceil(len(primeiras) / nc)
    fig, axs = plt.subplots(nr, nc, figsize=(6.2 * nc, 3.6 * nr), squeeze=False)
    for ax, r in zip(axs.ravel(), primeiras):
        m = (r['trel'] >= 0) & (r['trel'] <= a.janela)
        ax2 = ax.twinx()
        ax.plot(r['trel'][m], r['cols']['downsample_time_ms'][m], color='tab:blue', lw=1, label='Downsample Time')
        ax2.plot(r['trel'][m], r['cols']['pca_time_ms'][m], color='tab:orange', lw=1, label='PCA Time')
        ax.set_title(f'n={r["n"]} pontos de busca, r_max={r["r"]:g} m', fontsize=10)
        ax.set_xlabel('Simulation time (s)'); ax.set_ylabel('Downsample time (ms)', color='tab:blue')
        ax2.set_ylabel('PCA time (ms)', color='tab:orange'); ax.set_xlim(0, a.janela)
        handles = ax.get_lines() + ax2.get_lines()
    for ax in axs.ravel()[len(primeiras):]:
        ax.axis('off')
    fig.suptitle('Tempo de execucao por quadro processado (estilo Fig. 7)', fontsize=11)
    fig.legend(handles=handles, loc='lower center', ncol=2, fontsize=9)
    fig.tight_layout(rect=[0, 0.04, 1, 0.97])
    fig.savefig(os.path.join(saida, 'fig7_estilo_artigo.png'), dpi=150); plt.close(fig)

    # ---- decomposicao do tempo do quadro
    ordem = [(k, rot) for k, rot in [('pre_ms', 'pre (TF, conversao)'), ('downsample_time_ms', 'downsample'),
             ('coarse_ms', 'filtro de grade'), ('kdtree_ms', 'KD-tree'), ('pca_loop_ms', 'laco PCA'), ('post_ms', 'pos (areas, marcadores)')]]
    tem = [(k, rot) for k, rot in ordem if all(k + '_mean' in r['wfull'] for r in runs)]
    cfg_ord = sorted(cfgs.items())
    fig, ax = plt.subplots(figsize=(max(6, 1.1 * len(cfg_ord) + 3), 4.5))
    base = np.zeros(len(cfg_ord)); x = np.arange(len(cfg_ord))
    for k, rot in tem:
        v = np.array([agrega([r['wfull'].get(k + '_mean') for r in rs])[0] for _, rs in cfg_ord])
        ax.bar(x, v, bottom=base, label=rot); base += v
    tot = np.array([agrega([r['wfull'].get('frame_total_ms_mean') for r in rs])[0] for _, rs in cfg_ord])
    ax.plot(x, tot, 'k_', ms=22, mew=2, label='total do callback')
    cic = np.array([agrega([r['wfull'].get('ciclo_ms') for r in rs])[0] for _, rs in cfg_ord])
    ax.plot(x, cic, 'r_', ms=22, mew=2, label='ciclo entre quadros processados')
    ax.set_xticks(x); ax.set_xticklabels([f'n={n}\nr={r:g}' for (r, n), _ in cfg_ord], fontsize=8)
    ax.set_ylabel('ms por quadro (media)'); ax.set_title('Onde vai o tempo de cada quadro'); ax.legend(fontsize=7, loc='center left', bbox_to_anchor=(1.01, 0.5))
    fig.tight_layout(); fig.savefig(os.path.join(saida, 'decomposicao_quadro.png'), dpi=150); plt.close(fig)

    # ---- PCA vs n e vs r
    def serie(filtro, xkey):
        pts = sorted([(k[1] if xkey == 'n' else k[0], *agrega([r['wfull'].get('pca_time_ms_mean') for r in rs])) for k, rs in cfgs.items() if filtro(k)])
        return pts
    rbase = min(k[0] for k in cfgs); nbase = max(set(k[1] for k in cfgs), key=lambda v: sum(1 for k in cfgs if k[1] == v))
    sn, sr = serie(lambda k: k[0] == rbase, 'n'), serie(lambda k: k[1] == nbase, 'r')
    paineis = [(p, xl, tt) for p, xl, tt in ((sn, 'pontos de busca n', f'r_max = {rbase:g} m'), (sr, 'r_max (m)', f'n = {nbase}')) if len(p) > 1]
    if paineis:
        fig, axs = plt.subplots(1, len(paineis), figsize=(5 * len(paineis), 3.8), squeeze=False)
        for ax, (p, xl, tt) in zip(axs.ravel(), paineis):
            ax.errorbar([q[0] for q in p], [q[1] for q in p], yerr=[0 if math.isnan(q[2]) else q[2] for q in p], marker='o', capsize=3)
            ax.set_xlabel(xl); ax.set_ylabel('PCA time medio (ms)'); ax.set_title(tt); ax.grid(alpha=.3)
        fig.tight_layout(); fig.savefig(os.path.join(saida, 'pca_vs_n_e_r.png'), dpi=150); plt.close(fig)

    # ---- resumo no terminal
    print(f'\n{len(runs)} rodadas analisadas ({len(pulados)} puladas). Janelas: {a.janela:g} s e {a.varredura:g} s apos o inicio da varredura.')
    for p in pulados:
        print('  pulada:', p)
    for r in runs:
        if r['aviso']:
            print('  AVISO', r['nome'], r['aviso'])
        if r['aviso_mem']:
            print(f'  AVISO {r["nome"]}: maquina sob pressao de memoria no inicio (swap {r["swap_mb"]} MB, livre {r["mem_mb"]} MB): tempos podem estar inflados')
    print(f'\n{"config":<10}{"rep":>4}{"quadros":>9}{"Hz":>6}{"down":>7}{"pca":>7}{"kdtree":>8}{"laco":>7}{"pre":>7}{"pos":>7}{"total":>7}{"ciclo":>7}{"fora":>7}{"aceit%":>8}{"voxel":>8}{"grade-%":>8}{"known":>7}{"conf":>6}')
    for r in runs:
        s = r['wfull']
        if s['n_quadros'] < 3:
            print(f'{r["nome"]}: poucos quadros na janela'); continue
        print(f'{r["config"]:<10}{r["rep"]:>4}{s["n_quadros"]:>9}{s["taxa_hz"]:>6.1f}{s["downsample_time_ms_mean"]:>7.1f}{s["pca_time_ms_mean"]:>7.1f}'
              f'{s.get("kdtree_ms_mean", float("nan")):>8.1f}{s.get("pca_loop_ms_mean", float("nan")):>7.1f}{s.get("pre_ms_mean", float("nan")):>7.1f}'
              f'{s.get("post_ms_mean", float("nan")):>7.1f}{s["frame_total_ms_mean"]:>7.1f}{s["ciclo_ms"]:>7.0f}{s["fora_callback_ms"]:>7.0f}'
              f'{100 * s["taxa_aceitacao"]:>8.1f}{s["n_voxel_mean"]:>8.0f}{100 * s["frac_removida_grade"]:>8.1f}{s["n_known_fim"]:>7.0f}{s["n_confirmed_fim"]:>6.0f}')
    print(f'\n(tempos em ms, medias na varredura de {a.varredura:g} s; "fora" = ciclo - callback; "grade-%" = pontos removidos pelo filtro de grade)')
    print('Arquivos em', saida)


if __name__ == '__main__':
    main()