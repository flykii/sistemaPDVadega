"""
Repasse a terceiros.

O repasse já entra no resultado como custo da venda (preco_custo_unitario do item).
Por isso o pagamento sai do dinheiro como "mercadoria" e não vira despesa de novo:
só a diferença entre o pago e o calculado altera o lucro.
"""
from datetime import datetime, time
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.core.models import AuditService
from apps.core.operational_day import get_operational_today
from apps.empresas.models import Empresa
from apps.vendas.models import ItemVenda

from .models import CategoriaDespesa, FluxoCaixa, RepasseTerceiro
from .services import FinancialService

ZERO = Decimal('0.00')
CENTAVO = Decimal('0.01')
NOME_CATEGORIA = 'Repasse a Terceiros'


def valor_do_item(item) -> Decimal:
    """Mesmo critério do relatório de terceiros: custo gravado na venda ou, se zerado, o percentual atual."""
    valor = (item.quantidade * item.preco_custo_unitario).quantize(CENTAVO)
    if valor == ZERO and item.subtotal > ZERO:
        pct = item.produto.percentual_repasse
        pct = Decimal('70.00') if pct is None else pct
        valor = (item.subtotal * pct / 100).quantize(CENTAVO)
    return valor


def _nome_do_terceiro(fornecedor) -> str:
    if not fornecedor:
        return 'Sem Fornecedor'
    return fornecedor.nome_fantasia or fornecedor.razao_social


class RepasseService:

    @staticmethod
    def itens_pendentes(empresa, start_dt, end_dt):
        return (
            ItemVenda.objects.filter(
                empresa=empresa, produto__is_produto_terceiro=True, venda__status='CONCLUIDA',
                venda__data_venda__gte=start_dt, venda__data_venda__lte=end_dt,
                repasses__isnull=True,
            )
            .select_related('produto__fornecedor_principal', 'venda')
            .order_by('venda__data_venda', 'id')
        )

    @staticmethod
    def pendencias(empresa, start_dt, end_dt) -> list:
        grupos = {}
        for item in RepasseService.itens_pendentes(empresa, start_dt, end_dt):
            fornecedor = item.produto.fornecedor_principal
            chave = fornecedor.id if fornecedor else 0
            grupo = grupos.setdefault(chave, {
                'fornecedor_id': chave, 'nome': _nome_do_terceiro(fornecedor),
                'quantidade': Decimal('0'), 'vendido': ZERO, 'devido': ZERO,
                'produtos': set(), 'itens': [],
            })
            grupo['quantidade'] += item.quantidade
            grupo['vendido'] += item.subtotal
            grupo['devido'] += valor_do_item(item)
            grupo['produtos'].add(item.produto.nome)
            grupo['itens'].append(item)
        for grupo in grupos.values():
            grupo['produtos'] = sorted(grupo['produtos'])
        return sorted(grupos.values(), key=lambda g: g['nome'])

    @staticmethod
    @transaction.atomic
    def registrar(empresa, usuario, fornecedor_id: int, start_dt, end_dt, valor_conferido: Decimal,
                  valor_pago: Decimal, data_pagamento, forma_pagamento: str = 'PIX',
                  pago_por_fora: bool = False, percentual=None, sessao_caixa=None,
                  observacao: str = '') -> RepasseTerceiro:
        # Um repasse por vez em cada empresa: impede quitar a mesma venda duas vezes
        Empresa.objects.select_for_update().get(pk=empresa.pk)

        grupo = next((g for g in RepasseService.pendencias(empresa, start_dt, end_dt)
                      if g['fornecedor_id'] == fornecedor_id), None)
        if not grupo:
            raise ValueError("Não há repasse pendente para este terceiro no período.")
        if grupo['devido'] != valor_conferido:
            raise ValueError(
                f"O valor pendente mudou para R$ {grupo['devido']:.2f}. Revise antes de confirmar."
            )

        hoje = get_operational_today()
        if data_pagamento > max(hoje, timezone.localdate()):
            raise ValueError("A data do pagamento não pode ser no futuro.")

        if pago_por_fora:
            valor_pago = ZERO
        else:
            valor_pago = Decimal(valor_pago).quantize(CENTAVO)
            if valor_pago <= ZERO:
                raise ValueError("Informe um valor maior que zero ou marque que já foi pago de outra forma.")

        conta = None
        if not pago_por_fora:
            conta = RepasseService._lancar_pagamento(
                empresa, usuario, grupo, valor_pago, data_pagamento, forma_pagamento,
                sessao_caixa, observacao
            )

        repasse = RepasseTerceiro.objects.create(
            empresa=empresa,
            fornecedor_id=fornecedor_id or None,
            terceiro_nome=grupo['nome'],
            vendas_de=timezone.localtime(grupo['itens'][0].venda.data_venda).date(),
            vendas_ate=timezone.localtime(grupo['itens'][-1].venda.data_venda).date(),
            valor_vendido=grupo['vendido'],
            valor_calculado=grupo['devido'],
            percentual_informado=percentual,
            valor_pago=valor_pago,
            pago_por_fora=pago_por_fora,
            data_pagamento=data_pagamento,
            conta_pagar=conta,
            usuario=usuario,
            observacao=observacao.strip()[:255],
        )
        repasse.itens.set(grupo['itens'])

        AuditService.registrar(
            empresa=empresa, usuario=usuario, acao='REPASSE_TERCEIRO_REGISTRADO',
            entidade='RepasseTerceiro', entidade_id=repasse.id,
            descricao=f"Repasse a {grupo['nome']}: calculado R$ {grupo['devido']:.2f}, pago R$ {valor_pago:.2f}",
            dados_posteriores={
                'valor_calculado': str(grupo['devido']), 'valor_pago': str(valor_pago),
                'pago_por_fora': pago_por_fora, 'data_pagamento': str(data_pagamento),
            }
        )
        return repasse

    @staticmethod
    def _lancar_pagamento(empresa, usuario, grupo, valor, data_pagamento, forma, sessao_caixa, observacao):
        categoria, _ = CategoriaDespesa.objects.get_or_create(
            empresa=empresa, nome=NOME_CATEGORIA, defaults={'grupo_dre': 'MERCADORIA'}
        )
        if categoria.grupo_dre != 'MERCADORIA':
            categoria.grupo_dre = 'MERCADORIA'
            categoria.save(update_fields=['grupo_dre'])

        conta = FinancialService.cadastrar_despesa_avulsa(
            empresa=empresa, descricao=f"Repasse a terceiro: {grupo['nome']}", valor=valor,
            categoria=categoria, data_competencia=data_pagamento, data_vencimento=data_pagamento,
            usuario=usuario, observacoes=observacao,
        )
        retroativo = data_pagamento < get_operational_today()
        pagamento = FinancialService.pagar_conta_despesa(
            conta=conta, valor_pago=valor, forma_pagamento=forma,
            # Pagamento de outro dia não pode sair da gaveta do caixa aberto agora
            sessao_caixa=None if retroativo else sessao_caixa,
            usuario=usuario, observacao="Repasse a terceiro",
        )
        conta.refresh_from_db()
        conta.data_pagamento = data_pagamento
        conta.save(update_fields=['data_pagamento'])
        if retroativo:
            momento = timezone.make_aware(datetime.combine(data_pagamento, time(12, 0)))
            type(pagamento).objects.filter(pk=pagamento.pk).update(data_hora=momento)
            FluxoCaixa.objects.filter(empresa=empresa, referencia_origem=f"DESPESA-{conta.id}").update(
                data_movimento=momento
            )
        return conta
