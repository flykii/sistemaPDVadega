from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from apps.caixas.models import Caixa
from apps.caixas.services import CashService
from apps.core.operational_day import get_operational_today
from apps.empresas.models import Empresa
from apps.financeiro.models import RepasseTerceiro
from apps.financeiro.repasse import RepasseService
from apps.produtos.models import Produto
from apps.relatorios.services import ReportService
from apps.usuarios.models import Usuario
from apps.vendas.services import SaleService

D = Decimal


class RepasseTerceiroTests(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(razao_social="Loja Teste", nome_fantasia="Loja Teste", cnpj="11111111000111")
        self.usuario = Usuario.objects.create_user(
            username="gestor_repasse", password="senha-de-teste", empresa=self.empresa, cargo='ADMIN')
        caixa = Caixa.objects.create(empresa=self.empresa, nome="Caixa 1", codigo_identificador="CX-1")
        self.sessao = CashService.abrir_caixa(caixa, self.usuario, D('100.00'))
        self.recarga = Produto.objects.create(
            empresa=self.empresa, codigo_barras="REC15", nome="Recarga 15", preco_venda=D('15.00'),
            is_produto_terceiro=True, percentual_repasse=D('93.33'), sem_estoque=True)
        self.hoje = get_operational_today()
        self.periodo = ReportService.parse_periodo('mes_atual', '', '')

    def _vender(self):
        return SaleService.processar_venda(
            empresa=self.empresa, operador=self.usuario, sessao_caixa=self.sessao,
            itens_data=[{'produto_id': self.recarga.id, 'quantidade': 1}],
            pagamentos_data=[{'forma': 'PIX', 'valor': '15.00', 'troco': '0.00'}])

    def _pendencias(self):
        return RepasseService.pendencias(self.empresa, self.periodo['start_datetime'], self.periodo['end_datetime'])

    def _numeros(self):
        vendas = ReportService.get_vendas_report(
            self.empresa, self.periodo['start_datetime'], self.periodo['end_datetime'])
        from apps.relatorios.dre import DreService
        d_inicio = self.hoje.replace(day=1)
        d_fim = (d_inicio + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        args = (self.periodo['start_datetime'], self.periodo['end_datetime'])
        return (DreService.calcular_resultado(self.empresa, vendas, *args, d_inicio, d_fim),
                DreService.calcular_dinheiro(self.empresa, *args))

    def _registrar(self, **extra):
        dados = dict(
            empresa=self.empresa, usuario=self.usuario, fornecedor_id=0,
            start_dt=self.periodo['start_datetime'], end_dt=self.periodo['end_datetime'],
            valor_conferido=D('14.00'), valor_pago=D('14.00'), data_pagamento=self.hoje)
        dados.update(extra)
        return RepasseService.registrar(**dados)

    def test_pagar_o_calculado_sai_do_dinheiro_sem_mudar_o_lucro(self):
        self._vender()
        dre_antes, caixa_antes = self._numeros()
        self.assertEqual(self._pendencias()[0]['devido'], D('14.00'))
        self._registrar()
        dre, caixa = self._numeros()
        self.assertEqual(dre['lucro_liquido'], dre_antes['lucro_liquido'])
        self.assertEqual(dre['ajuste_repasse'], D('0'))
        self.assertEqual(caixa['saidas_mercadoria'] - caixa_antes['saidas_mercadoria'], D('14.00'))
        self.assertEqual(self._pendencias(), [])

    def test_pagar_diferente_ajusta_o_lucro_so_pela_diferenca(self):
        self._vender()
        antes = self._numeros()[0]['lucro_liquido']
        self._registrar(valor_pago=D('13.50'), percentual=D('90.00'))
        dre = self._numeros()[0]
        self.assertEqual(dre['ajuste_repasse'], D('-0.50'))
        self.assertEqual(dre['lucro_liquido'], antes + D('0.50'))

    def test_pago_por_fora_da_baixa_sem_mexer_em_dinheiro_nem_lucro(self):
        self._vender()
        dre_antes, caixa_antes = self._numeros()
        repasse = self._registrar(pago_por_fora=True)
        dre, caixa = self._numeros()
        self.assertIsNone(repasse.conta_pagar)
        self.assertEqual(dre['lucro_liquido'], dre_antes['lucro_liquido'])
        self.assertEqual(caixa['saidas'], caixa_antes['saidas'])
        self.assertEqual(self._pendencias(), [])

    def test_nao_paga_duas_vezes_e_venda_nova_volta_a_ficar_pendente(self):
        self._vender()
        self._registrar()
        with self.assertRaisesMessage(ValueError, "Não há repasse pendente"):
            self._registrar()
        self._vender()
        self.assertEqual(self._pendencias()[0]['devido'], D('14.00'))

    def test_recusa_se_o_valor_mudou_ou_a_data_e_futura(self):
        self._vender()
        self._vender()
        with self.assertRaisesMessage(ValueError, "valor pendente mudou"):
            self._registrar()
        with self.assertRaisesMessage(ValueError, "futuro"):
            self._registrar(valor_conferido=D('28.00'), data_pagamento=self.hoje + timedelta(days=3))
        self.assertFalse(RepasseTerceiro.objects.exists())

    def test_data_retroativa_vale_no_dinheiro_e_nao_sai_da_gaveta(self):
        self._vender()
        ontem = self.hoje - timedelta(days=1)
        saldo = self.sessao.saldo_esperado
        repasse = self._registrar(data_pagamento=ontem, forma_pagamento='DINHEIRO', sessao_caixa=self.sessao)
        self.assertEqual(repasse.conta_pagar.data_pagamento, ontem)
        self.assertEqual(repasse.conta_pagar.pagamentos_detalhes.get().data_hora.date(), ontem)
        self.assertEqual(self.sessao.saldo_esperado, saldo)

    def test_tela_mostra_pendencia_e_confirma(self):
        self._vender()
        self.client.force_login(self.usuario)
        pagina = self.client.get(reverse('relatorio_terceiros'))
        self.assertContains(pagina, "A repassar: R$ 14,00")
        resposta = self.client.post(reverse('registrar_repasse'), {
            'fornecedor_id': '0', 'periodo': 'mes_atual', 'valor_conferido': '14.00', 'valor_pago': '14.00',
            'data_pagamento': self.hoje.isoformat(), 'forma_pagamento': 'PIX', 'percentual': ''})
        self.assertEqual(resposta.status_code, 302)
        self.assertEqual(RepasseTerceiro.objects.get().valor_pago, D('14.00'))

    def test_operador_nao_confirma_repasse(self):
        self._vender()
        operador = Usuario.objects.create_user(
            username="operador_repasse", password="senha-de-teste", empresa=self.empresa, cargo='OPERADOR')
        self.client.force_login(operador)
        self.client.post(reverse('registrar_repasse'), {
            'fornecedor_id': '0', 'periodo': 'mes_atual', 'valor_conferido': '14.00', 'valor_pago': '14.00',
            'data_pagamento': self.hoje.isoformat(), 'forma_pagamento': 'PIX'})
        self.assertFalse(RepasseTerceiro.objects.exists())

    def test_repasse_sem_terceiro_mostra_mensagem_clara(self):
        self._vender()
        self.client.force_login(self.usuario)
        resposta = self.client.post(reverse('registrar_repasse'), {
            'fornecedor_id': '', 'periodo': 'mes_atual', 'valor_conferido': '14.00', 'valor_pago': '14.00',
            'data_pagamento': self.hoje.isoformat(), 'forma_pagamento': 'PIX'}, follow=True)
        self.assertContains(resposta, "Terceiro inválido")
        self.assertNotContains(resposta, "invalid literal")
        self.assertFalse(RepasseTerceiro.objects.exists())

    def test_conta_paga_de_repasse_nao_troca_de_categoria(self):
        from apps.financeiro.models import CategoriaDespesa
        self._vender()
        conta = self._registrar().conta_pagar
        loja = CategoriaDespesa.objects.create(empresa=self.empresa, nome="Loja", grupo_dre='OPERACIONAL')
        self.client.force_login(self.usuario)
        self.client.post(reverse('despesa_editar', args=[conta.pk]), {
            'descricao': conta.descricao, 'categoria_id': str(loja.id), 'valor': '14.00',
            'data_competencia': self.hoje.isoformat(), 'data_vencimento': self.hoje.isoformat()})
        conta.refresh_from_db()
        self.assertEqual(conta.categoria.grupo_dre, 'MERCADORIA')


class TelasCorrigidasTests(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(razao_social="Loja Telas", nome_fantasia="Loja Telas", cnpj="22222222000122")
        self.usuario = Usuario.objects.create_user(
            username="gestor_telas", password="senha-de-teste", empresa=self.empresa, cargo='ADMIN')
        self.client.force_login(self.usuario)

    def test_abrir_endereco_de_gerar_fixas_nao_gera_nada(self):
        from apps.financeiro.models import ContaPagar, DespesaRecorrente
        DespesaRecorrente.objects.create(
            empresa=self.empresa, descricao="Aluguel", valor_estimado=D('100.00'),
            data_inicio=get_operational_today().replace(day=1))
        resposta = self.client.get(reverse('gerar_previsoes'))
        self.assertEqual(resposta.status_code, 302)
        self.assertFalse(ContaPagar.objects.exists())
        self.client.post(reverse('gerar_previsoes'))
        self.assertEqual(ContaPagar.objects.count(), 1)

    def test_movimentacoes_abre_com_baixa_sem_usuario(self):
        from apps.produtos.services import StockService
        produto = Produto.objects.create(
            empresa=self.empresa, codigo_barras="P1", nome="Produto", preco_custo=D('2.00'), preco_venda=D('5.00'))
        StockService.add_stock(produto, D('5'), motivo="Entrada")
        resposta = self.client.get(reverse('movimentacoes_list'))
        self.assertEqual(resposta.status_code, 200)
        self.assertContains(resposta, "Sistema")
