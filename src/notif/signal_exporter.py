"""
Signal exporter — DESATIVADO 2026-08-20 (decoupling crypto-bot).

O crypto-bot agora gera os próprios sinais BB via hl-market-ingestor
(HL mainnet como fonte). Este módulo virou no-op: as chamadas em
engine.py/divergence_processor.py permanecem (sem toque), mas nada é
escrito em SIGNAL_DIR. Alertas Telegram seguem 100% intactos.

Remoção completa = refatoração futura (deletar call sites + arquivo).
"""
from loguru import logger


def export_signal(alert_type: str, condition: str, symbol: str,
                  interval: str, **kwargs) -> None:
    """No-op: crypto-bot gera sinais próprios (hl-market-ingestor)."""
    logger.debug(f"signal export skipped (disabled): {alert_type} {symbol}")
