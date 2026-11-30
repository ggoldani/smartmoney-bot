# task.md — SMB: port do fix RANGE preso (invalidação Dow em estrutura mista)

## Contexto
Gold reportou bug no crypto-bot (ETH 1d 20/08): triângulo contrátil (LH↓ + HL↑) que rompe
pra cima ficava preso em RANGE — breakout invisível ao gate Dow. Fix validado no crypto-bot
(`1f48f7b`, 100/100 testes, walk-forward sweep confirmou 3-3). SMB `structure.py` é port
verbatim do `e55dd46` (PRÉ-fix) → **o bug existe lá**. Meta `invalidated` no SMB (engine
L332, templates L284) é consumido por presença da chave → códigos novos RANGE_BREAK_*
fluem sem mudança de engine/template.

## Decisões (herdadas do ciclo crypto-bot, medidas)
- Invalidação por close VALE para estrutura mista: breakout de consolidação = evento Dow
- Códigos: LH_BROKEN/HL_BROKEN quando (lh or hh)/(ll or hl); RANGE_BREAK_UP/DOWN senão
- Só não marca quando estrutura limpa JÁ diz a mesma direção (not (hh and hl) / not (lh and ll))
- Pivôs 3-3 uniformes mantidos; live-hysteresis NO-GO não porta

## Tasks
- [ ] T1: TDD — portar 2 testes de regressão (range breakout up/down + up invalidada por HL)
      para tests/test_structure.py (convenções SMB), ver falhas
- [ ] T2: port VERBATIM do bloco de invalidação do crypto-bot trendlib L100-112 →
      structure.py L92-108 + docstring do módulo
- [ ] T3: pytest full ≥ 369+2 passed
- [ ] T4: deploy `DOCKER_BUILDKIT=1 COMPOSE_DOCKER_CLI_BUILD=1 docker compose up -d --build`
- [ ] T5: verify: bot.log "Starting main bot" + "WebSocket connected" + 0 errors
- [ ] T6: blueprint sync — docstring header (e55dd46 → 1f48f7b), skill smartmoney-bot
      (seção BB trend filter: invalidação em estrutura mista), test count
- [ ] T7: commit único

## Verification
- testes novos falham ANTES do fix, passam DEPOIS
- suíte full sem regressão
- bot vivo pós-deploy (log file, não docker logs)
