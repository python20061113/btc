"""Parse exchange match receipts, without guessing net shares from gross fills."""
from datetime import datetime

WEI=10**18


def actual_match_totals(rows, order_hash, action):
    gross_shares=gross_cash=share_fees=cash_fees=fee_value=0
    seen=set();executed_ms=0;count=0
    for row in rows:
        taker=row.get('taker') or {}
        if str(taker.get('hash','')).lower()!=str(order_hash).lower():continue
        identity=(row.get('transactionHash'),row.get('settlementId'))
        if not any(identity):raise ValueError('成交回执缺少唯一标识')
        if identity in seen:continue
        seen.add(identity)
        quantity=int(row['amountFilled']);price=int(row['priceExecuted'])
        fee=taker.get('fee')
        if quantity<=0 or not 0<price<=WEI or not isinstance(fee,dict):raise ValueError('成交金额或手续费回执无效')
        charge=int(fee['amount']);kind=fee['type']
        if charge<0 or kind not in ('SHARES','COLLATERAL'):raise ValueError('未知手续费类型')
        gross_shares+=quantity;gross_cash+=quantity*price//WEI
        if kind=='SHARES':share_fees+=charge;fee_value+=charge*price//WEI
        else:cash_fees+=charge;fee_value+=charge
        stamp=datetime.fromisoformat(str(row['executedAt']).replace('Z','+00:00'))
        if stamp.tzinfo is None:raise ValueError('成交时间缺少时区')
        executed_ms=max(executed_ms,int(stamp.timestamp()*1000));count+=1
    if not count:return None
    if action=='buy':
        net=gross_shares-share_fees
        if net<=0:raise ValueError('扣费后份额无效')
        maker,taker=gross_cash+cash_fees,net
    else:
        net=gross_cash-cash_fees
        if net<0:raise ValueError('扣费后卖回金额无效')
        maker,taker=gross_shares+share_fees,net
    return dict(gross_filled_wei=gross_shares,gross_filled_shares=gross_shares/WEI,
                filled_shares=(gross_shares-share_fees)/WEI if action=='buy' else gross_shares/WEI,
                maker_amount=maker/WEI,taker_amount=taker/WEI,fees_usdt=fee_value/WEI,
                executed_ms=executed_ms,accounting_source='EXCHANGE_MATCH_RECEIPTS')
