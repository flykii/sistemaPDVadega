"""Cenário com valores calculados à mão para o DRE e o movimento de dinheiro."""
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, Client
from django.urls import reverse

from apps.caixas.models import Caixa
from apps.caixas.services import CashService
from apps.clientes.models import Cliente, Fornecedor
from apps.compras.services import PurchaseService
from apps.core.operational_day import get_operational_today
from apps.empresas.models import Empresa
from apps.financeiro.models import CategoriaDespesa, ContaReceber
from apps.financeiro.services import FinancialService
from apps.produtos.models import Produto
from apps.produtos.services import StockService
from apps.relatorios.services import ReportService
from apps.usuarios.models import Usuario
from apps.vendas.services import SaleService

D = Decimal


class DreDashboardTestCase(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(razao_social="Adega DRE LTDA", nome_fantasia="Adega DRE", cnpj="55566677000188")
        self.outra = Empresa.objects.create(razao_social="Outra LTDA", nome_fantasia="Outra", cnpj="99988877000166")
        self.user = Usuario.objects.create_user(
            username="gestor_dre", password="senha-de-teste", empresa=self.empresa, cargo='GERENTE'
        )
        caixa = Caixa.objects.create(empresa=self.empresa, nome="Caixa 1", codigo_identificador="CX-1")
        self.sessao = CashService.abrir_caixa(caixa, self.user, D('500.00'))
        self.produto = Produto.objects.create(
            empresa=self.empresa, codigo_barras="789", nome="Cerveja",
            preco_custo=D('60.00'), preco_venda=D('100.00'), estoque_atual=D('100.000')
        )
        self.cliente = Cliente.objects.create(empresa=self.empresa, nome="Cliente Fiado", limite_credito=D('5000.00'))

        # Venda 1: 10 un = 1000, desconto 50 -> 950 no PIX (custo 600)
        self._vender(10, 'PIX', '950.00', desconto='50.00')
        # Venda 2: 2 un = 200 no fiado (custo 120)
        self._vender(2, 'CREDIARIO', '200.00', cliente=self.cliente)

        self.hoje = get_operational_today()

        self._despesa('Aluguel', '100.00', 'OPERACIONAL', pagar=True)
        self._despesa('Energia a pagar', '40.00', 'OPERACIONAL', pagar=False)
        self._despesa('Pro-labore', '80.00', 'PESSOAL', pagar=True)
        self._despesa('DAS', '30.00', 'IMPOSTO', pagar=False)
        self._despesa('Maquininha', '20.00', 'TAXA_PAGAMENTO', pagar=True)
        self._despesa('Juros', '5.00', 'FINANCEIRA', pagar=True)
        self._despesa('Compra avulsa de bebidas', '500.00', 'MERCADORIA', pagar=True)
        self._despesa('Freezer novo', '900.00', 'INVESTIMENTO', pagar=False)
        self._despesa('Retirada do dono', '300.00', 'RETIRADA', pagar=True)

        # Compra pelo módulo de compras: gera conta a pagar, que não é despesa
        fornecedor = Fornecedor.objects.create(empresa=self.empresa, razao_social="Distribuidora", nome_fantasia="Distribuidora")
        PurchaseService.criar_pedido_compra(
            empresa=self.empresa, fornecedor=fornecedor, numero_nota="1",
            itens_data=[{'produto_id': self.produto.id, 'quantidade': 5, 'preco_custo_unitario': '60.00'}],
            data_vencimento=self.hoje, usuario=self.user
        )

    def _vender(self, qtd, forma, valor, desconto='0.00', cliente=None):
        SaleService.processar_venda(
            empresa=self.empresa, operador=self.user, sessao_caixa=self.sessao, cliente=cliente,
            itens_data=[{'produto_id': self.produto.id, 'quantidade': qtd, 'preco_venda': '100.00'}],
            pagamentos_data=[{'forma': forma, 'valor': valor, 'troco': '0.00'}],
            desconto=D(desconto)
        )

    def _despesa(self, nome, valor, grupo, pagar, competencia=None, vencimento=None):
        categoria, _ = CategoriaDespesa.objects.get_or_create(
            empresa=self.empresa, nome=f"Cat {nome}", defaults={'grupo_dre': grupo}
        )
        return FinancialService.cadastrar_despesa_avulsa(
            empresa=self.empresa, descricao=nome, valor=D(valor), categoria=categoria,
            data_competencia=competencia or self.hoje, data_vencimento=vencimento or self.hoje,
            forma_pagamento='PIX', pago_imediatamente=pagar, usuario=self.user
        )

    def _dados(self, periodo='mes_atual'):
        return ReportService.get_dashboard_gerencial(self.empresa, ReportService.parse_periodo(periodo))

    def test_dre_linha_a_linha(self):
        dre = self._dados()['dre']
        esperado = {
            'receita_bruta': '1200.00', 'descontos': '50.00', 'vendas_liquidas': '1150.00',
            'impostos': '30.00', 'receita_liquida': '1120.00', 'cmv': '720.00', 'lucro_bruto': '400.00',
            'taxas_pagamento': '20.00', 'despesas_operacionais': '140.00', 'despesas_pessoal': '80.00',
            'resultado_operacional': '160.00', 'despesas_financeiras': '5.00', 'lucro_liquido': '155.00',
            'total_despesas_resultado': '245.00', 'fora_mercadoria': '800.00',
            'fora_investimento': '900.00', 'fora_retirada': '300.00',
        }
        for chave, valor in esperado.items():
            self.assertEqual(dre[chave], D(valor), chave)
        self.assertEqual(dre['lucro_bruto'] - dre['total_despesas_resultado'], dre['lucro_liquido'])

    def test_dinheiro_separado_do_resultado(self):
        dinheiro = self._dados()['dinheiro']
        self.assertEqual(dinheiro['entradas'], D('950.00'))  # fiado não é dinheiro ainda
        self.assertEqual(dinheiro['saidas_mercadoria'], D('500.00'))
        self.assertEqual(dinheiro['saidas_despesas'], D('205.00'))  # 100 + 80 + 20 + 5
        self.assertEqual(dinheiro['saidas_retirada'], D('300.00'))
        self.assertEqual(dinheiro['saldo'], D('-55.00'))

    def test_grafico_diario_fecha_com_cards(self):
        vendas = self._dados()['vendas_atual']
        self.assertEqual(sum(d['total'] for d in vendas['vendas_por_dia']), D('1150.00'))
        self.assertEqual(sum(d['lucro'] for d in vendas['vendas_por_dia']), D('430.00'))

    def test_vale_a_competencia_e_nao_o_vencimento(self):
        mes_passado = self.hoje.replace(day=1) - timedelta(days=1)
        self._despesa('Conta antiga', '70.00', 'OPERACIONAL', pagar=False, competencia=mes_passado, vencimento=self.hoje)
        dados = self._dados()
        self.assertEqual(dados['dre']['despesas_operacionais'], D('140.00'))
        self.assertEqual(self._dados('mes_anterior')['dre']['despesas_operacionais'], D('70.00'))
        self.assertEqual(dados['dre_ant']['despesas_operacionais'], D('70.00'))

    def test_despesa_sem_categoria_conta_e_gera_aviso(self):
        FinancialService.cadastrar_despesa_avulsa(
            empresa=self.empresa, descricao="Sem categoria", valor=D('10.00'),
            data_competencia=self.hoje, data_vencimento=self.hoje, usuario=self.user
        )
        dados = self._dados()
        self.assertEqual(dados['dre']['lucro_liquido'], D('145.00'))
        self.assertIn('Despesas sem categoria', [a['titulo'] for a in dados['pendencias']])

    def test_isolamento_entre_empresas(self):
        dados = ReportService.get_dashboard_gerencial(self.outra, ReportService.parse_periodo('mes_atual'))
        self.assertEqual(dados['dre']['lucro_liquido'], D('0.00'))
        self.assertEqual(dados['dinheiro']['saidas'], D('0.00'))

    def test_tela_inicial_e_cadastro_de_categoria(self):
        client = Client()
        client.force_login(self.user)
        resp = client.get(reverse('dashboard'))
        self.assertContains(resp, 'Resultado do Período (DRE gerencial)')
        self.assertContains(resp, 'Dinheiro que Entrou e Saiu')

        # Os cards mantêm o visual antigo, mas os valores vêm do DRE e do quadro de dinheiro
        dre, dinheiro = resp.context['dre'], resp.context['dinheiro']

        def reais(valor):
            return f"R$ {valor:.2f}".replace('.', ',')

        html = resp.content.decode()
        cards = html[html.index('CARDS DE KPI'):html.index('Resultado do Período')]
        for rotulo in ('Faturamento Líquido', 'Despesas', 'Balanço', 'Lucro Bruto'):
            self.assertIn(rotulo, cards)
        self.assertIn(reais(dre['total_despesas_resultado']), cards)
        self.assertIn(reais(dinheiro['saldo']), cards)
        self.assertIn(reais(dre['lucro_bruto']), cards)
        rotulo = 'Lucro Líquido' if dre['lucro_liquido'] >= 0 else 'Prejuízo'
        self.assertIn(f"{rotulo}: {reais(dre['lucro_liquido'])}", cards)
        self.assertNotIn('Lucro Real', cards)

        resp = client.get(reverse('categoria_despesa_nova'))
        self.assertContains(resp, 'name="grupo_dre"')

    # --- Regras confirmadas pelo dono da loja -----------------------------------

    def test_custo_medio_ponderado(self):
        produto = Produto.objects.create(
            empresa=self.empresa, codigo_barras="111", nome="Lata",
            preco_custo=D('3.22'), preco_venda=D('4.50'), estoque_atual=D('209.000')
        )
        StockService.add_stock(produto, D('50'), motivo="Compra", preco_custo=D('2.88'), usuario=self.user)
        produto.refresh_from_db()
        self.assertEqual(produto.preco_custo, D('2.880'))  # último pago, como na lista
        self.assertEqual(produto.custo_vigente, D('3.154'))  # (209*3,22 + 50*2,88) / 259

        venda = SaleService.processar_venda(
            empresa=self.empresa, operador=self.user, sessao_caixa=self.sessao,
            itens_data=[{'produto_id': produto.id, 'quantidade': 1, 'preco_venda': '4.50'}],
            pagamentos_data=[{'forma': 'PIX', 'valor': '4.50', 'troco': '0.00'}]
        )
        self.assertEqual(venda.itens.get().preco_custo_unitario, D('3.15'))

        produto.refresh_from_db()
        produto.nome = "Lata 350"
        produto.save()  # salvar sem mexer no custo mantém a média
        self.assertEqual(produto.custo_vigente, D('3.154'))

        produto.preco_custo = D('3.00')  # correção manual: a média recomeça
        produto.save()
        produto.refresh_from_db()
        self.assertIsNone(produto.custo_medio)
        self.assertEqual(produto.custo_vigente, D('3.000'))

    def test_produto_de_terceiro_nao_usa_media(self):
        produto = Produto.objects.create(
            empresa=self.empresa, codigo_barras="222", nome="Faca", preco_venda=D('100.00'),
            is_produto_terceiro=True, percentual_repasse=D('70.00'), estoque_atual=D('2.000')
        )
        StockService.add_stock(produto, D('1'), motivo="Entrada", preco_custo=D('10.00'), usuario=self.user)
        produto.refresh_from_db()
        self.assertIsNone(produto.custo_medio)
        self.assertEqual(produto.custo_vigente, D('70.000'))

    def test_taxa_da_maquininha_entra_no_resultado(self):
        self.empresa.taxa_cartao_debito_pct = D('1.60')
        self.empresa.taxa_cartao_credito_pct = D('2.55')
        self.empresa.save()
        self._vender(1, 'CARTAO_DEBITO', '100.00')   # 1,60
        self._vender(2, 'CARTAO_CREDITO', '200.00')  # 5,10
        conta = ContaReceber.objects.get(empresa=self.empresa)
        FinancialService.receber_pagamento_conta(
            conta=conta, valor_pago=D('200.00'), forma_pagamento='CARTAO_DEBITO', usuario=self.user
        )  # 3,20
        dados = self._dados()
        self.assertEqual(dados['dre']['taxas_estimadas'], D('9.90'))
        # 155,00 + lucro bruto das duas vendas novas (300 - 180) - 9,90
        self.assertEqual(dados['dre']['lucro_liquido'], D('265.10'))
        self.assertEqual(dados['dinheiro']['taxas_maquininha'], D('9.90'))

    def test_parcela_de_financiamento_so_juro_entra_no_resultado(self):
        # Valores do extrato do banco
        aberta = self._despesa('Parcela 20', '776.08', '', pagar=False)
        aberta.valor_amortizacao = D('724.93')
        aberta.save()
        futuro = self.hoje + timedelta(days=200)
        antecipada = self._despesa('Parcela 21', '776.08', '', pagar=False, competencia=futuro, vencimento=futuro)
        antecipada.valor_amortizacao = D('744.94')
        antecipada.save()
        FinancialService.pagar_conta_despesa(
            conta=antecipada, valor_pago=D('696.92'), forma_pagamento='PIX',
            usuario=self.user, quitar_com_desconto=True
        )
        antecipada.refresh_from_db()
        self.assertEqual((antecipada.status, antecipada.saldo, antecipada.desconto_obtido),
                         ('PAGA', D('0.00'), D('79.16')))

        dados = self._dados()
        dre = dados['dre']
        self.assertEqual(dre['despesas_financeiras'], D('56.15'))  # 5,00 + juro 51,15
        self.assertEqual(dre['desconto_antecipacao'], D('48.02'))  # 744,94 - 696,92
        self.assertEqual(dre['fora_amortizacao'], D('1469.87'))
        self.assertEqual(dre['lucro_liquido'], D('151.87'))
        self.assertEqual(dre['lucro_bruto'] - dre['total_despesas_resultado'], dre['lucro_liquido'])
        self.assertEqual(dados['dinheiro']['saidas_divida'], D('696.92'))

    def test_desconto_em_conta_comum_reduz_a_despesa(self):
        conta = self._despesa('Conta com desconto', '50.00', 'OPERACIONAL', pagar=False)
        FinancialService.pagar_conta_despesa(
            conta=conta, valor_pago=D('45.00'), forma_pagamento='PIX',
            usuario=self.user, quitar_com_desconto=True
        )
        self.assertEqual(self._dados()['dre']['despesas_operacionais'], D('185.00'))

    def test_conta_paga_pode_ser_classificada_sem_mudar_valores(self):
        conta = self._despesa('Lancada sem grupo', '60.00', 'OPERACIONAL', pagar=True)
        retirada = CategoriaDespesa.objects.get(empresa=self.empresa, nome='Cat Retirada do dono')
        client = Client()
        client.force_login(self.user)
        url = reverse('despesa_editar', args=[conta.pk])
        self.assertContains(client.get(url), 'Conta já paga')
        client.post(url, {
            'descricao': 'Outro nome', 'valor': '999.00', 'categoria_id': retirada.id,
            'data_competencia': str(self.hoje), 'data_vencimento': str(self.hoje),
        })
        conta.refresh_from_db()
        self.assertEqual((conta.categoria, conta.valor, conta.valor_pago, conta.status, conta.descricao),
                         (retirada, D('60.00'), D('60.00'), 'PAGA', 'Lancada sem grupo'))
        self.assertEqual(self._dados()['dre']['despesas_operacionais'], D('140.00'))
        self.assertContains(client.get(reverse('contas_pagar_list') + '?status=PAGAS'), url)

    def test_telas_novas_e_salvar_taxas(self):
        self.user.cargo = 'ADMIN'
        self.user.save()
        client = Client()
        client.force_login(self.user)
        url = reverse('configuracoes')
        self.assertContains(client.get(url), 'Taxas da Maquininha')
        client.post(url, {'action': 'salvar_taxas', 'taxa_cartao_debito_pct': '1.60',
                          'taxa_cartao_credito_pct': '2,55', 'taxa_pix_pct': ''})
        client.post(url, {'action': 'salvar_taxas', 'taxa_cartao_debito_pct': '90'})  # recusada
        client.post(url, {'action': 'salvar_taxas', 'taxa_cartao_debito_pct': 'NaN'})  # recusada
        self.empresa.refresh_from_db()
        self.assertEqual((self.empresa.taxa_cartao_debito_pct, self.empresa.taxa_cartao_credito_pct),
                         (D('1.60'), D('2.55')))

        self.assertContains(client.get(reverse('despesa_nova')), 'name="valor_amortizacao"')
        conta = self._despesa('Aberta', '10.00', 'OPERACIONAL', pagar=False)
        self.assertContains(client.get(reverse('pagar_despesa', args=[conta.pk])), 'quitar_com_desconto')
        self.assertContains(client.get(reverse('produto_editar', args=[self.produto.pk])), 'custo médio')

    def test_despesa_fixa_do_mes_anterior(self):
        from datetime import date
        from apps.financeiro.models import DespesaRecorrente
        from apps.relatorios.dre import DreService

        self.user.cargo = 'ADMIN'
        self.user.save()
        client = Client()
        client.force_login(self.user)
        client.post(reverse('despesa_recorrente_nova'), {
            'descricao': 'Salario', 'valor_estimado': '1600.00', 'dia_vencimento': '6',
            'data_inicio': '2026-10-07', 'data_fim': '2027-01-10', 'refere_mes_anterior': 'on',
        })
        salario = DespesaRecorrente.objects.get(empresa=self.empresa, descricao='Salario')
        self.assertTrue(salario.refere_mes_anterior)
        self.assertContains(client.get(reverse('despesa_recorrente_editar', args=[salario.pk])),
                            'id="refere_mes_anterior" checked')

        conta, = FinancialService.gerar_previsoes_despesas_recorrentes(self.empresa, 1, 2027)
        self.assertEqual((conta.data_competencia, conta.data_vencimento, conta.recorrente_competencia),
                         (date(2026, 12, 1), date(2027, 1, 6), '2027-01'))

        def faltam(ano, mes, ultimo):
            return DreService._recorrentes_sem_lancamento(
                self.empresa, date(ano, mes, 1), date(ano, mes, ultimo))

        self.assertEqual(faltam(2026, 8, 31), 0)   # antes de começar
        self.assertEqual(faltam(2026, 9, 30), 1)   # falta gerar a que vence em outubro
        self.assertEqual(faltam(2026, 12, 31), 0)  # a de janeiro já foi gerada
        self.assertEqual(faltam(2027, 1, 31), 0)   # a de fevereiro está fora da vigência
