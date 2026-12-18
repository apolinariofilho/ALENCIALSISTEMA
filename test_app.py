from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlencode
from uuid import uuid4
import unittest
import app

class FinanceTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "test.sqlite3"
        with app.database(self.db) as conn:
            app.initialize(conn)

    def operation(self, action, **fields):
        app.mutate(self.db, {"token": str(uuid4()),"action":action, **fields})

    def create(self, **fields):
        self.operation("create", **{"kind":"R","name":"Projeto <teste>","amount":"1000",
                                     "competence":"2026-01-10","due":"2026-02-01", **fields})

    def settle(self, amount, day="2026-02-01"):
        self.operation("settle",title="1",amount=amount,day=day)

    def reverse(self, amount, day="2026-03-02", title="1", movement="1"):
        self.operation("reverse",title=title,amount=amount,day=day,movement=movement)

    def test_competence_and_cash_with_partial_then_final(self):
        self.create()
        self.settle("400")
        with app.database(self.db) as conn:
            row = conn.execute(app.TITLE_QUERY).fetchone()
            self.assertEqual(row["amount"]-row["paid"],60000)
            self.assertEqual(app.status(row,"2026-02-02"),"Parcial · vencido")
            self.assertEqual(app.totals(conn,"2026-01"),(100000,0))
            self.assertEqual(app.totals(conn,"2026-02"),(0,40000))
        self.settle("600","2026-03-01")
        with app.database(self.db) as conn:
            self.assertEqual(app.status(conn.execute(app.TITLE_QUERY).fetchone(),"2026-03-02"),"Liquidado")
            self.assertEqual(app.totals(conn,"2026-03"),(0,60000))

    def test_expense_and_reversal(self):
        self.create(kind="P")
        self.settle("1000")
        self.reverse("250")
        with self.assertRaises(ValueError):
            self.reverse("751")
        self.reverse("750")
        with app.database(self.db) as conn:
            self.assertEqual(app.totals(conn,"2026-01"),(-100000,0))
            self.assertEqual(app.totals(conn,"2026-02"),(0,-100000))
            self.assertEqual(app.totals(conn,"2026-03"),(0,100000))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM movements").fetchone()[0],3)

    def test_cancellation_requires_reversal(self):
        self.create()
        self.settle("9")
        with self.assertRaises(ValueError):
            self.operation("cancel",title="1")
        self.reverse("9")
        self.operation("cancel",title="1")
        with self.assertRaises(ValueError):
            self.settle("1")
        with app.database(self.db) as conn:
            self.assertEqual(app.status(conn.execute(app.TITLE_QUERY).fetchone(),"2026-03-05"),"Cancelado")
            self.assertEqual(app.totals(conn,"2026-01"),(0,0))

    def test_retry_deduplicates_and_failed_request_rolls_back(self):
        self.create()
        data = {"token":str(uuid4()),"action":"settle","title":"1","amount":"1001","day":"2026-02-01"}
        with self.assertRaises(ValueError):
            app.mutate(self.db,data)
        data["amount"]="100"
        app.mutate(self.db,data)
        app.mutate(self.db,data)
        with app.database(self.db) as conn:
            self.assertEqual(conn.execute(app.TITLE_QUERY).fetchone()["paid"],10000)

    def test_concurrent_settlements_do_not_overpay(self):
        self.create()
        def job(_):
            try:
                self.settle("700")
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(job,range(2)),[True,False])

    def test_reversal_requires_correct_title_and_date(self):
        self.create()
        self.create()
        self.settle("30")
        with self.assertRaises(ValueError):
            self.reverse("10",title="2")
        with self.assertRaises(ValueError):
            self.reverse("10",day="2026-01-01")
        with self.assertRaises(ValueError):
            self.reverse("10",movement="99")

    def test_validations(self):
        self.assertEqual(app.cents("1,23"),123)
        for value in ("0","NaN","-1","Infinity","3.333","1e90","texto"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                app.cents(value)
        for fields in ({"kind":"X"},{"name":" "},{"due":"2026-02-29"},{"competence":"20260101"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.create(**fields)

    def test_filters_empty_and_html_escaping(self):
        self.create()
        self.create(kind="P",name="Fornecedor")
        with app.database(self.db) as conn:
            html=app.render(conn,{"view":["ledger"],"kind":["R"]})
            self.assertIn("Projeto &lt;teste&gt;",html)
            self.assertNotIn("Fornecedor",html)
            conn.execute("DELETE FROM titles")
            self.assertIn("Nenhum lançamento",app.render(conn,{"view":["ledger"]}))

    def test_account_create_edit_inactivate_and_reactivate(self):
        fields = {"name":"Caixa <local>","institution":"","account_kind":"Caixinha",
                  "branch":"001","number":"0002-3","opening":"-15,50","opening_day":"2026-12-01"}
        self.operation("account_create",**fields)
        self.operation("account_update",title="1",**{**fields,"name":"Caixa atualizado"})
        self.operation("account_toggle",title="1",active="0")
        with app.database(self.db) as conn:
            row = conn.execute("SELECT * FROM bank_accounts").fetchone()
            self.assertEqual((row["name"],row["opening"],row["active"]),("Caixa atualizado",-1550,0))
            self.assertNotIn("Caixa atualizado",app.render(conn,{"view":["accounts"]}))
        self.operation("account_toggle",title="1",active="1")
        with app.database(self.db) as conn:
            self.assertEqual(conn.execute("SELECT active FROM bank_accounts").fetchone()[0],1)
        for override in ({"opening":"0,001"},{"name":" "},{"account_kind":"Outro"}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.operation("account_create",**{**fields,**override})

    def test_navigation_receivables_payables_and_movements(self):
        self.create(name="Projeto Alfa")
        self.create(kind="P",name="Fornecedor Beta")
        self.settle("400")
        with app.database(self.db) as conn:
            payables=app.render(conn,{"view":["payables"]})
            receivables=app.render(conn,{"view":["receivables"]})
            movements=app.render(conn,{"view":["movements"],"month":["2026-02"]})
        self.assertIn("Fornecedor Beta",payables)
        self.assertNotIn("Projeto Alfa",payables)
        self.assertIn("Projeto Alfa",receivables)
        self.assertNotIn("Fornecedor Beta",receivables)
        self.assertIn("Projeto Alfa",movements)
        self.assertIn("R$ 400,00",movements)

    def test_contacts_lifecycle_validation_and_filters(self):
        fields = {"name":"Agência Exemplo","trade_name":"Exemplo","contact_kind":"both",
                  "document":"123.456.789-00","contact_name":"Contato","email":"teste@example.com","phone":"11999999999"}
        self.operation("contact_create",**fields)
        with self.assertRaisesRegex(ValueError,"já está cadastrado"):
            self.operation("contact_create",**{**fields,"document":"12345678900"})
        self.operation("contact_update",title="1",**{**fields,"trade_name":"Estúdio"})
        with app.database(self.db) as conn:
            for role in ("customer","supplier"):
                html=app.render(conn,{"view":["contacts"],"role":[role],"q":["ESTÚDIO"]})
                self.assertIn("Agência Exemplo",html)
        self.operation("contact_toggle",title="1",active="0")
        with app.database(self.db) as conn:
            self.assertIn("Nenhum cadastro encontrado",app.render(conn,{"view":["contacts"],"active":["1"]}))
            self.assertIn("Agência Exemplo",app.render(conn,{"view":["contacts"],"active":["0"]}))
        self.operation("contact_toggle",title="1",active="1")
        with app.database(self.db) as conn:
            self.assertEqual(conn.execute("SELECT active FROM contacts").fetchone()[0],1)
        with self.assertRaisesRegex(ValueError,"e-mail"):
            self.operation("contact_create",**{**fields,"email":"inválido"})

    def test_installments_keep_total_and_monthly_anchor(self):
        self.create(amount="100",due="2026-01-31",installments="3")
        with app.database(self.db) as conn:
            rows = conn.execute(app.TITLE_QUERY+" ORDER BY t.due").fetchall()
            self.assertEqual([r["amount"] for r in rows],[3333,3333,3334])
            self.assertEqual([r["due"] for r in rows],["2026-01-31","2026-02-28","2026-03-31"])
            self.assertEqual(len({r["installment_group"] for r in rows}),1)
            self.assertEqual(app.totals(conn,"2026-01"),(10000,0))

    def test_title_edit_links_archive_and_settlement_guard(self):
        self.operation("category_create",kind="R",name="Serviços")
        self.operation("contact_create",name="Cliente Teste",trade_name="",contact_kind="customer",
                       document="",contact_name="",email="",phone="")
        self.create(contact_id="1",category_id="1")
        self.settle("400")
        update = {"title":"1","kind":"R","name":"Editado","amount":"900","competence":"2026-01-10",
                  "due":"2026-02-01","contact_id":"1","category_id":"1","notes":"Proposta"}
        self.operation("category_toggle",title="1",active="0")
        self.operation("update",**update)
        with self.assertRaises(ValueError):
            self.operation("update",**{**update,"amount":"399"})
        with self.assertRaises(ValueError):
            self.create(category_id="1")
        with self.assertRaises(ValueError):
            self.create(kind="P",contact_id="1")
        with app.database(self.db) as conn:
            row=conn.execute(app.TITLE_QUERY).fetchone()
            self.assertEqual((row["name"],row["amount"],row["paid"],row["contact_name"],row["category_name"]),
                             ("Editado",90000,40000,"Cliente Teste","Serviços"))

    def test_dashboard_dre_and_reports_respect_financial_period(self):
        self.create(name="=Projeto sintético")
        self.create(kind="P",amount="250")
        self.settle("400")
        with app.database(self.db) as conn:
            home=app.render(conn,{"view":["home"],"month":["2026-01"]})
            self.assertIn("Receitas e despesas registradas",home)
            self.assertIn("R$ 250,00",home)
            self.assertIn("últimos 6 meses",app.render(conn,{"view":["home"],"month":["2026-02"]}))
            dre=app.render(conn,{"view":["dre"],"month":["2026-01"]})
            self.assertIn("R$ 750,00",dre)
            self.assertNotIn("R$ 400,00",dre)
            cash=app.report_csv(conn,"2026-02","cash").decode("utf-8-sig")
            self.assertIn("'=Projeto sintético",cash)
            self.assertIn("400,00",cash)
            self.assertNotIn("400,00",app.report_csv(conn,"2026-01","cash").decode("utf-8-sig"))

    def test_guided_empty_state_entry_and_pending_actions(self):
        with app.database(self.db) as conn:
            self.assertIn("Seu painel começa com um lançamento",app.render(conn,{}))
        self.create(name="Entrada sintética")
        self.create(kind="P",name="Saída sintética",due="2026-03-01")
        with app.database(self.db) as conn:
            page=app.render(conn,{"view":["ledger"],"new":["P"],"state":["open"],"month":["2026-02"]})
            self.assertIn("Nova saída",page)
            self.assertIn("Salvar lançamento",page)
            self.assertIn("Confirmar recebimento",page)
            self.assertIn("Entrada sintética",page)
            self.assertNotIn("Saída sintética",page)

    def test_user_access_levels_and_last_active_owner(self):
        fields={"name":"Equipe", "email":"owner@example.com","role":"owner"}
        self.operation("user_create",**fields)
        with self.assertRaises(ValueError):
            self.operation("user_create",**fields)
        with self.assertRaises(ValueError):
            self.operation("user_toggle",title="1",active="0")
        with self.assertRaises(ValueError):
            self.operation("user_update",title="1",**{**fields,"role":"viewer"})
        self.operation("user_create",**{**fields,"email":"outro@example.com"})
        self.operation("user_toggle",title="1",active="0")
        with app.database(self.db) as conn:
            html=app.render(conn,{"view":["settings"]})
            self.assertIn("Níveis de acesso",html)
            self.assertIn("Inativo",html)

    def test_http_create_validation_redirect_and_origin(self):
        old_db=app.DB
        app.DB=self.db
        self.addCleanup(setattr,app,"DB",old_db)
        server=app.ThreadingHTTPServer(("127.0.0.1",0),app.Handler)
        self.addCleanup(server.server_close)
        worker=Thread(target=server.serve_forever,daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        host,port=server.server_address
        conn=HTTPConnection(host,port,timeout=5)
        self.addCleanup(conn.close)
        data={"token":str(uuid4()),"action":"create","kind":"P","name":"Despesa HTTP",
              "amount":"31,40","competence":"2026-02-01","due":"2026-02-04"}
        def request(method,path,fields=None,origin=None):
            conn.request(method,path,urlencode(fields) if fields else None,{"Origin":origin} if origin else {})
            response=conn.getresponse()
            return response.status,response.read().decode(errors="replace")
        self.assertEqual(request("POST","/",data)[0],403)
        origin=f"http://{host}:{port}"
        self.assertEqual(request("POST","/",{**data,"amount":"0"},origin)[0],400)
        self.assertEqual(request("POST","/",data,origin)[0],303)
        self.assertEqual(request("POST","/",{**data,"amount":"32"},origin)[0],409)
        code,body=request("GET","/?view=ledger&kind=P")
        self.assertEqual(code,200)
        self.assertIn("Despesa HTTP",body)
        self.assertIn("R$ 31,40",body)
        self.assertIn('/assets/design-system.css',body)
        css_code, css = request("GET","/assets/design-system.css")
        self.assertEqual(css_code,200)
        self.assertIn("--font-title",css)
        for path in ("/assets/poppins-600.ttf", "/assets/open-sans.ttf"):
            self.assertEqual(request("GET",path)[0],200)

if __name__ == "__main__":
    unittest.main()

