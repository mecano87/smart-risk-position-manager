# Smart Risk Position Manager

**Language:** Python 3.10+  
**Platform:** MetaTrader 5  
**Author:** Mohammed Ryiadh

## What It Does

Runs alongside any MT5 strategy and automatically handles all exit management:

| Feature | Description |
|---------|-------------|
| **Breakeven** | Moves SL to entry + offset once trade profits X pips |
| **TP1 partial close** | Closes 50% of position at 1:1 risk-reward |
| **ATR trailing stop** | Dynamically tightens SL as price moves in profit direction |
| **Circuit breaker** | Pauses management (or closes all) if daily loss exceeds limit |
| **Telegram alerts** | Sends notification for every management action |

## Key Design Decisions

- **Filling mode auto-detection**: The script checks `symbol_info.filling_mode`
  to use the correct order filling type (FOK / IOC / RETURN) for your broker.
  This prevents order rejection on brokers that don't support IOC.

- **Hard SL safety net**: This script optimizes exits but does NOT remove your
  original SL. Your EA's hard SL remains active as the last line of defense
  if the script disconnects.

- **Trail only in profit**: ATR trailing is activated only after breakeven —
  the stop never widens to expose more capital.

## Configuration

```python
BE_TRIGGER_PIPS    = 20      # pips profit before moving to breakeven
BE_OFFSET_PIPS     = 2       # SL placed 2 pips beyond entry
TRAIL_ATR_MULT     = 1.5     # trail = 1.5 × ATR
TP1_RATIO          = 0.5     # close 50% at TP1
MAX_DAILY_LOSS_USD = 200.0   # circuit breaker threshold
```

## Requirements

```bash
pip install MetaTrader5 requests numpy
```

## Run

```bash
python smart_risk_manager.py
```

Recommended: run on a VPS with a stable internet connection for 24/7 operation.
