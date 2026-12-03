"""
DRE gerencial (competência) e movimento de dinheiro (caixa) do dashboard.

São duas visões diferentes e não devem ser misturadas:
- Resultado (DRE): o que foi vendido no período, o custo do que foi vendido e as
  despesas que PERTENCEM ao período (data_competencia), pagas ou não.
- Dinheiro: o que efetivamente entrou e saiu no período, pela data do pagamento.
"""
import calendar
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import F, Q, Sum

from apps.caixas.models import MovimentacaoCaixa
from apps.core.operational_day import get_operational_today
from apps.financeiro.models import (
    ContaPagar, DespesaRecorrente, PagamentoContaPagar, PagamentoContaReceber, RepasseTerceiro
)
from apps.produtos.models import MovimentacaoEstoque
from apps.vendas.models import ItemVenda, PagamentoVenda

ZERO = Decimal('0.00')
CENTAVO = Decimal('0.01')

# Grupos que entram como linha do resultado
GRUPOS_NO_RESULTADO = ['IMPOSTO', 'TAXA_PAGAMENTO', 'OPERACIONAL', 'PESSOAL', 'FINANCEIRA']
# Grupos em que o dinheiro sai, mas não é despesa do resultado
# DIVIDA = parcela de financiamento; só o juro dela entra no resultado (tratado à parte)
GRUPOS_FORA_DO_RESULTADO = ['MERCADORIA', 'INVESTIMENTO', 'RETIRADA', 'DIVIDA']
CARTOES_E_PIX = {
    'CARTAO_DEBITO': 'taxa_cartao_debito_pct',
    'CARTAO_CREDITO': 'taxa_cartao_credito_pct',
    'PIX': 'taxa_pix_pct',
}

TERMOS_MERCADORIA = ['mercadoria', 'estoque', 'revenda', 'compra de produto', 'produtos para revenda']


def classificar_despesa(despesa) -> str:
    """Define em qual grupo do DRE uma conta a pagar se encaixa."""
    if despesa.valor_amortizacao is not None:
        return 'DIVIDA'
    # Conta gerada por compra: vira custo (CMV) somente quando o produto é vendido.
    if despesa.compra_id:
        return 'MERCADORIA'
    categoria = despesa.categoria
    if categoria and categoria.grupo_dre:
        return categoria.grupo_dre
    # Categorias sem grupo definido: regra por nome já usada pelo sistema.
    if not despesa.despesa_recorrente_id and categoria:
        nome = categoria.nome.lower()
        if any(termo in nome for termo in TERMOS_MERCADORIA):
            return 'MERCADORIA'
    return 'OPERACIONAL'


def _mes_seguinte(primeiro_dia: date) -> date:
    return primeiro_dia + timedelta(days=calendar.monthrange(primeiro_dia.year, primeiro_dia.month)[1])


def _soma(valores) -> Decimal:
    return sum(valores, ZERO)


def _brl(valor) -> str:
    """Valor com vírgula decimal, como no resto da tela (ex.: 8140,10)."""
    return f"{Decimal(valor):.2f}".replace('.', ',')


def estimar_taxas_maquininha(empresa, start_dt, end_dt) -> Decimal:
    """Taxa descontada pela maquininha nas vendas e nos fiados recebidos por cartão/PIX."""
    vendas = PagamentoVenda.objects.filter(
        empresa=empresa, venda__status='CONCLUIDA',
        venda__data_venda__gte=start_dt, venda__data_venda__lte=end_dt,
    )
    fiado = PagamentoContaReceber.objects.filter(
        empresa=empresa, data_hora__gte=start_dt, data_hora__lte=end_dt
    )
    total = ZERO
    for forma, campo in CARTOES_E_PIX.items():
        taxa = getattr(empresa, campo) or ZERO
        if not taxa:
            continue
        base = _soma(
            consulta.filter(forma_pagamento=forma).aggregate(t=Sum(F('valor') - F('troco')))['t'] or ZERO
            for consulta in (vendas, fiado)
        )
        total += (base * taxa / 100).quantize(CENTAVO)
    return total


def _encargos_de_parcelas(empresa, d_inicio, d_fim):
    """
    Juro = o que a parcela custa menos o que ela abate da dívida. Parcela paga conta na
    data do pagamento (antecipar muda o juro); em aberto, na competência.
    Retorna (juros, desconto ganho, amortização).
    """
    pagas = ['PAGA', 'PAGO']
    parcelas = ContaPagar.objects.filter(
        Q(status__in=pagas, data_pagamento__gte=d_inicio, data_pagamento__lte=d_fim)
        | (~Q(status__in=pagas) & Q(data_competencia__gte=d_inicio, data_competencia__lte=d_fim)),
        empresa=empresa, valor_amortizacao__isnull=False,
    ).exclude(status='CANCELADA')
    juros = ganho = amortizacao = ZERO
    for parcela in parcelas:
        diferenca = parcela.valor_final - parcela.valor_amortizacao
        if diferenca >= ZERO:
            juros += diferenca
        else:
            ganho -= diferenca
        amortizacao += parcela.valor_amortizacao
    return juros, ganho, amortizacao


class DreService:

    @staticmethod
    def calcular_resultado(empresa, vendas, start_dt, end_dt, d_inicio, d_fim) -> dict:
        """
        `vendas` é o retorno de ReportService.get_vendas_report do mesmo período,
        para que o dashboard e o DRE partam exatamente dos mesmos números.
        """
        despesas = list(
            ContaPagar.objects.filter(
                empresa=empresa,
                data_competencia__gte=d_inicio,
                data_competencia__lte=d_fim,
                valor_amortizacao__isnull=True,
            ).exclude(status='CANCELADA').select_related('categoria')
        )

        grupos = {g: ZERO for g in GRUPOS_NO_RESULTADO + GRUPOS_FORA_DO_RESULTADO}
        sem_categoria_qtd = 0
        sem_categoria_valor = ZERO

        for despesa in despesas:
            grupo = classificar_despesa(despesa)
            grupos[grupo] += despesa.valor_final
            if not despesa.categoria and not despesa.compra_id:
                sem_categoria_qtd += 1
                sem_categoria_valor += despesa.valor_final

        juros, ganho_antecipacao, amortizacao = _encargos_de_parcelas(empresa, d_inicio, d_fim)
        grupos['FINANCEIRA'] += juros
        taxas_estimadas = estimar_taxas_maquininha(empresa, start_dt, end_dt)

        descontos_fiado = (
            PagamentoContaReceber.objects.filter(
                empresa=empresa, data_hora__gte=start_dt, data_hora__lte=end_dt
            ).aggregate(t=Sum('valor_abatimento'))['t'] or ZERO
        )

        receita_bruta = vendas['faturamento_bruto']
        descontos = vendas['descontos_total']
        vendas_liquidas = vendas['faturamento_liquido']
        impostos = grupos['IMPOSTO']
        receita_liquida = vendas_liquidas - impostos
        cmv = Decimal(vendas['custo_total']).quantize(CENTAVO)
        lucro_bruto = receita_liquida - cmv

        taxas = grupos['TAXA_PAGAMENTO']
        operacionais = grupos['OPERACIONAL']
        pessoal = grupos['PESSOAL']
        resultado_operacional = lucro_bruto - taxas_estimadas - taxas - operacionais - pessoal

        financeiras = grupos['FINANCEIRA']
        # O repasse calculado já está no CMV: aqui entra só o que foi pago a mais ou a menos
        ajuste_repasse = _soma(
            r.valor_pago - r.valor_calculado
            for r in RepasseTerceiro.objects.filter(
                empresa=empresa, pago_por_fora=False,
                data_pagamento__gte=d_inicio, data_pagamento__lte=d_fim,
            )
        )
        lucro_liquido = (
            resultado_operacional - financeiras - descontos_fiado + ganho_antecipacao - ajuste_repasse
        )

        def pct(valor):
            return float(valor / receita_liquida * 100) if receita_liquida > ZERO else 0.0

        return {
            'receita_bruta': receita_bruta,
            'descontos': descontos,
            'vendas_liquidas': vendas_liquidas,
            'impostos': impostos,
            'receita_liquida': receita_liquida,
            'cmv': cmv,
            'lucro_bruto': lucro_bruto,
            'margem_bruta_pct': pct(lucro_bruto),
            'taxas_estimadas': taxas_estimadas,
            'taxas_pagamento': taxas,
            'desconto_antecipacao': ganho_antecipacao,
            'fora_amortizacao': amortizacao,
            'despesas_operacionais': operacionais,
            'despesas_pessoal': pessoal,
            'resultado_operacional': resultado_operacional,
            'despesas_financeiras': financeiras,
            'descontos_fiado': descontos_fiado,
            'ajuste_repasse': ajuste_repasse,
            'lucro_liquido': lucro_liquido,
            'margem_liquida_pct': pct(lucro_liquido),
            # Todas as despesas que reduzem o resultado, depois do lucro bruto
            'total_despesas_resultado': lucro_bruto - lucro_liquido,
            'fora_mercadoria': grupos['MERCADORIA'],
            'fora_investimento': grupos['INVESTIMENTO'],
            'fora_retirada': grupos['RETIRADA'],
            'sem_categoria_qtd': sem_categoria_qtd,
            'sem_categoria_valor': sem_categoria_valor,
        }

    @staticmethod
    def calcular_dinheiro(empresa, start_dt, end_dt) -> dict:
        """Dinheiro que entrou e saiu, pela data em que o pagamento foi registrado."""
        vendas_recebidas = (
            PagamentoVenda.objects.filter(
                empresa=empresa,
                venda__status='CONCLUIDA',
                venda__data_venda__gte=start_dt,
                venda__data_venda__lte=end_dt,
            ).exclude(forma_pagamento='CREDIARIO')
            .aggregate(t=Sum(F('valor') - F('troco')))['t'] or ZERO
        )

        fiado_recebido = (
            PagamentoContaReceber.objects.filter(
                empresa=empresa, data_hora__gte=start_dt, data_hora__lte=end_dt
            ).aggregate(t=Sum(F('valor') - F('troco')))['t'] or ZERO
        )

        pagamentos = list(
            PagamentoContaPagar.objects.filter(
                empresa=empresa, data_hora__gte=start_dt, data_hora__lte=end_dt
            ).select_related('conta_pagar__categoria')
        )
        por_grupo = {g: ZERO for g in GRUPOS_NO_RESULTADO + GRUPOS_FORA_DO_RESULTADO}
        for pagamento in pagamentos:
            por_grupo[classificar_despesa(pagamento.conta_pagar)] += pagamento.valor
        taxas_maquininha = estimar_taxas_maquininha(empresa, start_dt, end_dt)

        saidas_mercadoria = por_grupo['MERCADORIA']
        saidas_investimento = por_grupo['INVESTIMENTO']
        saidas_retirada = por_grupo['RETIRADA']
        saidas_despesas = _soma(por_grupo[g] for g in GRUPOS_NO_RESULTADO)
        pago_fora_do_caixa = _soma(
            p.valor for p in pagamentos if p.forma_pagamento == 'DINHEIRO_EXTERNO'
        )

        # Despesas lançadas direto no caixa, sem passar por contas a pagar
        caixa_direto = (
            MovimentacaoCaixa.objects.filter(
                empresa=empresa, tipo='DESPESA',
                data_hora__gte=start_dt, data_hora__lte=end_dt,
            ).exclude(motivo__startswith='Pagamento Despesa #')
            .aggregate(t=Sum('valor'))['t'] or ZERO
        )

        entradas = vendas_recebidas + fiado_recebido
        saidas = _soma(por_grupo.values()) + caixa_direto + taxas_maquininha

        return {
            'vendas_recebidas': vendas_recebidas,
            'fiado_recebido': fiado_recebido,
            'entradas': entradas,
            'saidas_mercadoria': saidas_mercadoria,
            'saidas_despesas': saidas_despesas,
            'saidas_investimento': saidas_investimento,
            'saidas_retirada': saidas_retirada,
            'saidas_divida': por_grupo['DIVIDA'],
            'taxas_maquininha': taxas_maquininha,
            'saidas_caixa_direto': caixa_direto,
            'saidas': saidas,
            'saldo': entradas - saidas,
            'pago_fora_do_caixa': pago_fora_do_caixa,
        }

    @staticmethod
    def listar_pendencias(empresa, resultado, dinheiro, start_dt, end_dt, d_inicio, d_fim) -> list:
        """Avisos sobre dados que podem deixar o lucro líquido diferente da realidade."""
        avisos = []

        def avisar(titulo, texto):
            avisos.append({'titulo': titulo, 'texto': texto})

        if resultado['sem_categoria_qtd']:
            avisar(
                'Despesas sem categoria',
                f"{resultado['sem_categoria_qtd']} lançamento(s), R$ {_brl(resultado['sem_categoria_valor'])}, "
                "foram contados como despesa da loja. Se algum for compra de mercadoria, retirada ou "
                "investimento, o lucro está menor que o real."
            )

        if resultado['vendas_liquidas'] > ZERO:
            faltando = []
            if not resultado['impostos']:
                faltando.append('impostos')
            if not resultado['taxas_pagamento'] and not resultado['taxas_estimadas']:
                faltando.append('taxas de cartão')
            if faltando:
                avisar(
                    'Sem ' + ' e '.join(faltando) + ' no período',
                    'Nada foi lançado nesse grupo. Se a loja paga, o lucro está maior que o real.'
                )

        if resultado['taxas_estimadas'] and resultado['taxas_pagamento']:
            avisar(
                'Confira se há taxa de cartão em dobro',
                f"Há R$ {_brl(resultado['taxas_estimadas'])} calculados pela taxa configurada e "
                f"R$ {_brl(resultado['taxas_pagamento'])} lançados como despesa de taxa. "
                "Lance só o que a maquininha não desconta (ex.: aluguel)."
            )

        sem_custo = ItemVenda.objects.filter(
            empresa=empresa, venda__status='CONCLUIDA',
            venda__data_venda__gte=start_dt, venda__data_venda__lte=end_dt,
            preco_custo_unitario__lte=0,
        ).aggregate(t=Sum('subtotal'))['t']
        if sem_custo:
            avisar(
                'Produtos vendidos sem custo cadastrado',
                f"R$ {_brl(sem_custo)} em itens com custo zero. O lucro está maior que o real."
            )

        # Baixas de estoque que não vieram de venda nem de cancelamento de compra
        baixas = (
            MovimentacaoEstoque.objects.filter(
                empresa=empresa, created_at__gte=start_dt, created_at__lte=end_dt,
                estoque_posterior__lt=F('estoque_anterior'),
                tipo__in=['SAIDA', 'AJUSTE'],
            ).exclude(Q(motivo__startswith='Venda #') | Q(motivo__startswith='Estorno por Cancelamento da Compra'))
        )
        valor_baixas = _soma(
            (m.quantidade * (m.preco_custo_unitario or ZERO)) for m in baixas
        ).quantize(CENTAVO)
        if valor_baixas > ZERO:
            avisar(
                'Baixas de estoque fora de venda',
                f"R$ {_brl(valor_baixas)} a preço de custo. Não estão no lucro, porque o sistema não "
                "distingue perda de correção de contagem."
            )

        if dinheiro['saidas_caixa_direto']:
            avisar(
                'Despesas lançadas direto no caixa',
                f"R$ {_brl(dinheiro['saidas_caixa_direto'])} não estão no resultado. "
                "Lance em Contas a Pagar para entrarem."
            )

        faltantes = DreService._recorrentes_sem_lancamento(empresa, d_inicio, d_fim)
        if faltantes:
            avisar(
                'Despesas fixas não geradas',
                f"{faltantes} ocorrência(s) mensal(is) cadastrada(s) ainda sem lançamento no período."
            )

        ultimo_dia = calendar.monthrange(d_fim.year, d_fim.month)[1]
        if d_inicio.day != 1 or d_fim.day != ultimo_dia:
            avisar(
                'Período não fecha mês inteiro',
                'Despesas mensais entram inteiras na data de competência. '
                'Para analisar o lucro, prefira o mês fechado.'
            )
        elif d_fim >= get_operational_today():
            avisar(
                'Período em andamento',
                'O resultado ainda vai mudar com novas vendas e despesas.'
            )

        return avisos

    @staticmethod
    def _recorrentes_sem_lancamento(empresa, d_inicio, d_fim) -> int:
        recorrentes = list(DespesaRecorrente.objects.filter(
            empresa=empresa, ativo=True, periodicidade='MENSAL'
        ))
        faltantes = 0
        mes = date(d_inicio.year, d_inicio.month, 1)
        while mes <= d_fim:
            proximo = _mes_seguinte(mes)
            if mes >= d_inicio:
                for r in recorrentes:
                    # Mês em que a conta é gerada (vence); pode ser o seguinte ao do resultado
                    ref = proximo if r.refere_mes_anterior else mes
                    if r.data_inicio >= _mes_seguinte(ref) or (r.data_fim and r.data_fim < ref):
                        continue
                    if not ContaPagar.objects.filter(
                        empresa=empresa, despesa_recorrente=r,
                        recorrente_competencia=f"{ref.year:04d}-{ref.month:02d}"
                    ).exists():
                        faltantes += 1
            mes = proximo
        return faltantes
