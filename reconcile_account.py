"""Explicit, evidence-backed paper-account correction; not a trading command."""
import argparse
from pathlib import Path
import json
from paper import Ledger

if __name__ == '__main__':
    parser=argparse.ArgumentParser(description='仅用于已核查公告后的本地模拟权益调整；不会重置账户亏损')
    parser.add_argument('--symbol',required=True)
    parser.add_argument('--shares',type=int,required=True)
    parser.add_argument('--cash-adjustment',type=float,required=True)
    parser.add_argument('--stop-price',type=float,required=True)
    parser.add_argument('--reference-prev-close',type=float,required=True)
    parser.add_argument('--previous-trade-date',required=True)
    parser.add_argument('--evidence',required=True,help='公告URL、日期及核算说明')
    parser.add_argument('--reference-before',type=float)
    args=parser.parse_args()
    ledger=Ledger(Path(__file__).resolve().parent/'data'/'paper_account.json')
    record=ledger.reconcile(args.symbol,args.shares,args.cash_adjustment,args.stop_price,
        args.reference_prev_close,args.previous_trade_date,args.evidence,
        reference_before=args.reference_before)
    print(json.dumps(record,ensure_ascii=True,indent=2))
