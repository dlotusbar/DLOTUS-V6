# Módulo isolado da Adeguinha D'Lotus. Não usa as coleções do bar.
import json, uuid
from pathlib import Path
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

class ProdutoAdega(BaseModel):
    nome: str
    categoria: str = "Outros"
    preco_compra: float = Field(ge=0, default=0)
    preco_venda: float = Field(ge=0, default=0)
    estoque: int = Field(ge=0, default=0)
    unidade_compra: str = "unidade"

class ItemVenda(BaseModel):
    id: str
    quantidade: int = Field(gt=0)

class VendaAdega(BaseModel):
    itens: list[ItemVenda]
    pagamento: str = "Dinheiro"

class ItemEntrada(BaseModel):
    id: str
    quantidade: int = Field(gt=0)
    preco_compra: float = Field(ge=0)

class EntradaAdega(BaseModel):
    itens: list[ItemEntrada]
    fornecedor: str = ""
    observacao: str = ""

class AjusteEstoque(BaseModel):
    quantidade: int = Field(ge=0)

def criar_rotas_adeguinha(db, require_perm):
    router = APIRouter(prefix="/adeguinha", tags=["Adeguinha D'Lotus"])
    auth = Depends(require_perm("adeguinha"))

    @router.post('/importar-inicial')
    async def importar_inicial(user=auth):
        dados=json.loads((Path(__file__).parent/'adeguinha_catalogo.json').read_text())
        novos=0
        for p in dados:
            chave=p['nome'].strip().casefold()
            preco=float(p.get('preco_compra_referencia') or 0)
            result=await db.adeguinha_produtos.update_one({'chave':chave}, {'$setOnInsert':{
                'id':str(uuid.uuid4()),'chave':chave,'nome':p['nome'],'categoria':p['categoria'],
                'preco_compra':preco,'preco_venda':0,'estoque':0,
                'unidade_compra':p.get('unidade_compra','unidade'),
                'observacao':p.get('observacao','')}},upsert=True)
            novos+=int(result.upserted_id is not None)
        return {'novos':novos,'total_referencia':len(dados)}

    @router.get('/produtos')
    async def listar(user=auth):
        return await db.adeguinha_produtos.find({}, {'_id':0}).sort('nome',1).to_list(length=5000)

    @router.post('/produtos')
    async def criar(p:ProdutoAdega,user=auth):
        chave=p.nome.strip().casefold()
        if not chave: raise HTTPException(400,'Nome obrigatório')
        doc=p.model_dump();doc.update(id=str(uuid.uuid4()),chave=chave)
        if await db.adeguinha_produtos.find_one({'chave':chave}):raise HTTPException(409,'Produto já cadastrado')
        await db.adeguinha_produtos.insert_one(doc)
        doc.pop('_id',None)
        return doc

    @router.put('/produtos/{pid}')
    async def editar(pid:str,p:ProdutoAdega,user=auth):
        doc=p.model_dump();doc['chave']=p.nome.strip().casefold()
        if not doc['chave']:raise HTTPException(400,'Nome obrigatório')
        existing=await db.adeguinha_produtos.find_one({'chave':doc['chave'],'id':{'$ne':pid}})
        if existing:raise HTTPException(409,'Produto já cadastrado')
        r=await db.adeguinha_produtos.update_one({'id':pid},{'$set':doc})
        if not r.matched_count:raise HTTPException(404,'Produto não encontrado')
        return {'ok':True}

    @router.post('/vendas')
    async def vender(v:VendaAdega,user=auth):
        if not v.itens:raise HTTPException(400,'Venda sem itens')
        ids=[i.id for i in v.itens]
        if len(ids)!=len(set(ids)):raise HTTPException(400,'Itens duplicados')
        produtos=await db.adeguinha_produtos.find({'id':{'$in':ids}},{'_id':0}).to_list(1000)
        por_id={p['id']:p for p in produtos}
        if len(por_id)!=len(ids):raise HTTPException(404,'Produto não encontrado')
        for i in v.itens:
            p=por_id[i.id]
            if p['estoque']<i.quantidade:raise HTTPException(409,'Estoque insuficiente: '+p['nome'])
            if p['preco_venda']<=0:raise HTTPException(400,'Defina o preço de venda: '+p['nome'])
        # Reserva estoque com condição, revertendo reservas anteriores em caso de falha.
        reservados=[]
        try:
            for i in v.itens:
                r=await db.adeguinha_produtos.update_one({'id':i.id,'estoque':{'$gte':i.quantidade}},{'$inc':{'estoque':-i.quantidade}})
                if not r.modified_count:raise HTTPException(409,'Estoque alterado durante a venda; tente novamente')
                reservados.append(i)
            linhas=[{'id':i.id,'nome':por_id[i.id]['nome'],'quantidade':i.quantidade,'preco_unitario':por_id[i.id]['preco_venda'],'subtotal':round(i.quantidade*por_id[i.id]['preco_venda'],2)} for i in v.itens]
            doc={'id':str(uuid.uuid4()),'data':datetime.now(timezone.utc).isoformat(),'itens':linhas,'pagamento':v.pagamento,'total':round(sum(x['subtotal'] for x in linhas),2),'usuario':user.get('username','')}
            await db.adeguinha_vendas.insert_one(doc)
            doc.pop('_id',None)
            return doc
        except Exception:
            for i in reservados:await db.adeguinha_produtos.update_one({'id':i.id},{'$inc':{'estoque':i.quantidade}})
            raise

    @router.post('/entradas')
    async def registrar_entrada(entrada:EntradaAdega,user=auth):
        if not entrada.itens: raise HTTPException(400,'Entrada sem produtos')
        ids=[i.id for i in entrada.itens]
        if len(ids)!=len(set(ids)):raise HTTPException(400,'Itens duplicados na entrada')
        produtos=await db.adeguinha_produtos.find({'id':{'$in':ids}},{'_id':0}).to_list(1000)
        por_id={p['id']:p for p in produtos}
        if len(por_id)!=len(ids):raise HTTPException(404,'Produto não encontrado')
        alterados=[]
        try:
            linhas=[]
            for i in entrada.itens:
                p=por_id[i.id]
                # Mantém o maior custo de compra já registrado.
                custo=max(float(p.get('preco_compra') or 0),i.preco_compra)
                await db.adeguinha_produtos.update_one({'id':i.id},{'$inc':{'estoque':i.quantidade},'$max':{'preco_compra':custo}})
                alterados.append(i)
                linhas.append({'id':i.id,'nome':p['nome'],'quantidade':i.quantidade,'preco_unitario':i.preco_compra,'subtotal':round(i.quantidade*i.preco_compra,2)})
            doc={'id':str(uuid.uuid4()),'data':datetime.now(timezone.utc).isoformat(),'tipo':'entrada','fornecedor':entrada.fornecedor.strip(),'observacao':entrada.observacao.strip(),'itens':linhas,'total':round(sum(x['subtotal'] for x in linhas),2),'usuario':user.get('username','')}
            await db.adeguinha_entradas.insert_one(doc)
            doc.pop('_id',None)
            return doc
        except Exception:
            for i in alterados:
                await db.adeguinha_produtos.update_one({'id':i.id},{'$inc':{'estoque':-i.quantidade}})
            raise

    @router.get('/entradas')
    async def entradas(user=auth):
        return await db.adeguinha_entradas.find({},{'_id':0}).sort('data',-1).limit(300).to_list(300)

    @router.get('/vendas')
    async def vendas(user=auth):
        return await db.adeguinha_vendas.find({},{'_id':0}).sort('data',-1).limit(300).to_list(300)
    return router
