from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError
from datetime import datetime, timezone
from uuid import uuid4

class Product(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    barcode: str = Field(default='', max_length=80)
    price: int = Field(ge=0, le=100000000)
    stock: int = Field(ge=0, le=1000000)

class Opening(BaseModel):
    amount: int = Field(ge=0, le=100000000)

class Sale(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    items: dict[str, int]
    payment: str

class Closing(BaseModel):
    counted: int = Field(ge=0, le=100000000)

def install(api, db, require_perm):
    # Single-document optimistic concurrency: stock, cash and sales commit together.
    collection = db.adeguinha_state_v1
    permission = require_perm('adeguinha')
    def stamp(): return datetime.now(timezone.utc).isoformat()
    async def state():
        try:
            await collection.update_one({'_id':'store'}, {'$setOnInsert':{'version':0,'products':[], 'cash':None,'sales':[], 'closures':[]}}, upsert=True)
        except DuplicateKeyError: pass
        return await collection.find_one({'_id':'store'}, {'_id':0})
    async def commit(s):
        version = s['version']
        s['version'] += 1
        result = await collection.update_one({'_id':'store','version':version}, {'$set':s})
        if not result.modified_count: raise HTTPException(409,'Dados alterados por outro operador. Atualize e tente novamente.')
        return s
    @api.get('/adeguinha')
    async def read(user=Depends(permission)):
        return await state()
    @api.post('/adeguinha/products')
    async def add(p: Product, user=Depends(permission)):
        s=await state(); s['products'].append(dict(p.model_dump(), id=str(uuid4())))
        return await commit(s)
    @api.put('/adeguinha/products/{pid}')
    async def edit(pid: str, p: Product, user=Depends(permission)):
        s=await state()
        for item in s['products']:
            if item['id']==pid:
                item.update(p.model_dump()); return await commit(s)
        raise HTTPException(404,'Produto não encontrado')
    @api.post('/adeguinha/open')
    async def open_cash(p: Opening, user=Depends(permission)):
        s=await state()
        if s['cash']: raise HTTPException(409,'Caixa já aberto')
        s['cash']={'id':str(uuid4()),'opening':p.amount,'at':stamp(),'operator':user.get('username')}
        return await commit(s)
    @api.post('/adeguinha/sale')
    async def sell(p: Sale, user=Depends(permission)):
        s=await state()
        if any(x['id']==p.id for x in s['sales']): return s
        if not s['cash']: raise HTTPException(409,'Abra o caixa primeiro')
        if not p.items or p.payment not in ['Dinheiro','Pix','Débito','Crédito']: raise HTTPException(400,'Venda inválida')
        lines=[]
        for pid, qty in p.items.items():
            item=next((x for x in s['products'] if x['id']==pid),None)
            if not item or qty<=0 or qty>item['stock']: raise HTTPException(400,'Quantidade ou estoque inválido')
            item['stock']-=qty
            lines.append({'name':item['name'],'qty':qty,'price':item['price']})
        s['sales'].append({'id':p.id,'cash_id':s['cash']['id'],'items':lines,'total':sum(x['qty']*x['price'] for x in lines),'payment':p.payment,'at':stamp(),'operator':user.get('username')})
        return await commit(s)
    @api.post('/adeguinha/close')
    async def close_cash(p: Closing, user=Depends(permission)):
        s=await state(); c=s['cash']
        if not c: raise HTTPException(409,'Caixa fechado')
        totals={k:sum(x['total'] for x in s['sales'] if x['cash_id']==c['id'] and x['payment']==k) for k in ['Dinheiro','Pix','Débito','Crédito']}
        expected=c['opening']+totals['Dinheiro']
        s['closures'].append(dict(c, totals=totals, expected=expected, counted=p.counted, difference=p.counted-expected, closed_at=stamp(), closed_by=user.get('username')))
        s['cash']=None
        return await commit(s)
