from decimal import Decimal

from django.test import TestCase

from apps.caixas.models import Caixa
from apps.caixas.services import CashService
from apps.empresas.models import Empresa
from apps.produtos.models import MovimentacaoEstoque, Produto
from apps.produtos.services import StockService
from apps.relatorios.services import ReportService
from apps.usuarios.models import Usuario
from apps.vendas.services import SaleService


class ProdutoSemEstoqueTests(TestCase):
    def setUp(self):
        self.empresa = Empresa.objects.create(razao_social="Loja Teste", nome_fantasia="Loja Teste", cnpj="11111111000111")
        self.usuario = Usuario.objects.create_user(
            username="gestor_recarga", password="senha-de-teste", empresa=self.empresa, cargo='ADMIN')
        caixa = Caixa.objects.create(empresa=self.empresa, nome="Caixa 1", codigo_identificador="CX-1")
        self.sessao = CashService.abrir_caixa(caixa, self.usuario, Decimal('0.00'))
        self.recarga = Produto.objects.create(
            empresa=self.empresa, codigo_barras="REC15", nome="Recarga 15", preco_venda=Decimal('15.00'),
            is_produto_terceiro=True, percentual_repasse=Decimal('93.33'), sem_estoque=True,
            estoque_atual=Decimal('5.000'))

    def _vender(self, produto, quantidade=1):
        total = produto.preco_venda * quantidade
        return SaleService.processar_venda(
            empresa=self.empresa, operador=self.usuario, sessao_caixa=self.sessao,
            itens_data=[{'produto_id': produto.id, 'quantidade': quantidade}],
            pagamentos_data=[{'forma': 'PIX', 'valor': str(total), 'troco': '0.00'}])

    def test_saldo_fica_sempre_zero_e_sem_alerta(self):
        self.recarga.refresh_from_db()
        self.assertEqual(self.recarga.estoque_atual, Decimal('0'))
        self.assertFalse(self.recarga.estoque_zerado)
        self.assertFalse(self.recarga.estoque_baixo)
        relatorio = ReportService.get_estoque_report(empresa=self.empresa)
        self.assertEqual(relatorio['qtd_zerados'], 0)
        self.assertEqual(relatorio['produtos_criticos'], [])
        self.assertEqual(relatorio['valor_total_custo'], Decimal('0'))

    def test_venda_nao_exige_saldo_nem_gera_baixa_e_guarda_o_repasse(self):
        venda = self._vender(self.recarga, 2)
        self.recarga.refresh_from_db()
        self.assertEqual(self.recarga.estoque_atual, Decimal('0'))
        self.assertFalse(MovimentacaoEstoque.objects.filter(produto=self.recarga).exists())
        self.assertEqual(venda.itens.get().preco_custo_unitario, Decimal('14.000'))

    def test_cancelamento_nao_cria_estoque_mesmo_se_a_opcao_for_desmarcada(self):
        venda = self._vender(self.recarga)
        Produto.objects.filter(pk=self.recarga.pk).update(sem_estoque=False)
        SaleService.cancelar_venda(venda.id, self.empresa, self.usuario, "teste")
        self.recarga.refresh_from_db()
        self.assertEqual(self.recarga.estoque_atual, Decimal('0'))
        self.assertFalse(MovimentacaoEstoque.objects.filter(produto=self.recarga).exists())

    def test_produto_comum_continua_exigindo_saldo_mesmo_sem_controle_rigido(self):
        comum = Produto.objects.create(
            empresa=self.empresa, codigo_barras="COM1", nome="Produto comum", preco_custo=Decimal('1.00'),
            preco_venda=Decimal('2.00'), controle_estoque=False)
        with self.assertRaisesMessage(ValueError, "Estoque insuficiente"):
            self._vender(comum)

    def test_produto_comum_baixa_e_devolve_no_cancelamento(self):
        comum = Produto.objects.create(
            empresa=self.empresa, codigo_barras="COM2", nome="Produto comum 2", preco_custo=Decimal('1.00'),
            preco_venda=Decimal('2.00'), estoque_atual=Decimal('3.000'))
        venda = self._vender(comum)
        comum.refresh_from_db()
        self.assertEqual(comum.estoque_atual, Decimal('2.000'))
        SaleService.cancelar_venda(venda.id, self.empresa, self.usuario, "teste")
        comum.refresh_from_db()
        self.assertEqual(comum.estoque_atual, Decimal('3.000'))

    def test_entrada_e_ajuste_sao_recusados(self):
        for operacao in (StockService.add_stock, StockService.remove_stock, StockService.adjust_stock):
            with self.assertRaisesMessage(ValueError, "item sem estoque"):
                operacao(self.recarga, 1, "teste")
