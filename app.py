from contextlib import contextmanager
from datetime import date
from calendar import monthrange
from decimal import Decimal, InvalidOperation
from html import escape
from io import StringIO
from urllib.parse import urlencode
import csv
from hashlib import sha256
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import sqlite3
import uuid

DB = Path(__file__).with_name("finance-local.sqlite3")
SCHEMA = """
CREATE TABLE IF NOT EXISTS titles (
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('R','P')),
 name TEXT NOT NULL, amount INTEGER NOT NULL CHECK(amount > 0),
 competence TEXT NOT NULL, due TEXT NOT NULL, canceled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS movements (
 id INTEGER PRIMARY KEY, title INTEGER NOT NULL REFERENCES titles(id),
 amount INTEGER NOT NULL CHECK(amount <> 0), day TEXT NOT NULL,
 reversal_of INTEGER REFERENCES movements(id)
);
CREATE TABLE IF NOT EXISTS bank_accounts (
 id INTEGER PRIMARY KEY, name TEXT NOT NULL, institution TEXT NOT NULL,
 kind TEXT NOT NULL, branch TEXT NOT NULL, number TEXT NOT NULL,
 opening INTEGER NOT NULL, opening_day TEXT NOT NULL,
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1))
);
CREATE TABLE IF NOT EXISTS contacts (
 id INTEGER PRIMARY KEY, name TEXT NOT NULL, trade_name TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('customer','supplier','both')),
 document TEXT NOT NULL, contact_name TEXT NOT NULL, email TEXT NOT NULL, phone TEXT NOT NULL,
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1))
);
CREATE UNIQUE INDEX IF NOT EXISTS contacts_document_unique ON contacts(document) WHERE document <> '';
CREATE TABLE IF NOT EXISTS categories (
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('R','P')),
 name TEXT NOT NULL COLLATE NOCASE, active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
 UNIQUE(kind,name)
);
CREATE TABLE IF NOT EXISTS workspace_users (
 id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE COLLATE NOCASE,
 role TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1))
);
CREATE TABLE IF NOT EXISTS requests (token TEXT PRIMARY KEY, payload_hash TEXT NOT NULL);
"""
TITLE_QUERY = """
SELECT t.*, c.name AS contact_name, g.name AS category_name, COALESCE((SELECT SUM(m.amount) FROM movements m WHERE m.title=t.id),0) AS paid
FROM titles t LEFT JOIN contacts c ON c.id=t.contact_id LEFT JOIN categories g ON g.id=t.category_id
"""

@contextmanager
def database(path=DB):
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        with conn:
            yield conn
    finally:
        conn.close()

def initialize(conn):
    conn.executescript(SCHEMA)
    conn.execute("BEGIN IMMEDIATE")
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(titles)")}
    additions = {
        "contact_id": "INTEGER REFERENCES contacts(id)",
        "category_id": "INTEGER REFERENCES categories(id)",
        "installment_group": "TEXT",
        "installment_number": "INTEGER",
        "installment_count": "INTEGER",
        "notes": "TEXT NOT NULL DEFAULT ''",
    }
    for name, declaration in additions.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE titles ADD COLUMN {name} {declaration}")


def cents(raw):
    try:
        amount = Decimal(raw.strip().replace(",", ".")) * 100
        if not amount.is_finite() or not (0 < amount <= 10**13) or amount != amount.to_integral_value():
            raise ValueError()
        return int(amount)
    except (InvalidOperation, ValueError):
        raise ValueError("Informe um valor positivo com até duas casas decimais.") from None

def iso(raw):
    if date.fromisoformat(raw).isoformat() != raw:
        raise ValueError("Informe uma data válida.")
    return raw

def money(amount):
    return "R$ " + f"{Decimal(amount)/100:,.2f}".translate(str.maketrans(",.",".,"))

def status(row, today):
    if row["canceled"]:
        return "Cancelado"
    if row["paid"] == row["amount"]:
        return "Liquidado"
    text = "Parcial" if row["paid"] else "Pendente"
    return text + (" · vencido" if row["due"] < today else "")

class RequestConflict(ValueError):
    pass


def mutate(path, data):
    with database(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        token = data["token"]
        uuid.UUID(token)
        payload = json.dumps(data, sort_keys=True, ensure_ascii=False).encode()
        digest = sha256(payload).hexdigest()
        previous = conn.execute("SELECT payload_hash FROM requests WHERE token=?", (token,)).fetchone()
        if previous:
            if previous["payload_hash"] != digest:
                raise RequestConflict("Esta solicitação já foi usada com outros dados.")
            return
        conn.execute("INSERT INTO requests VALUES (?,?)", (token,digest))
        action = data["action"]
        if action in ("account_create", "account_update", "account_toggle"):
            mutate_account(conn, action, data)
            return
        if action in ("contact_create", "contact_update", "contact_toggle"):
            mutate_contact(conn, action, data)
            return
        if action in ("user_create","user_update","user_toggle"):
            mutate_user(conn,action,data)
            return
        if action in ("category_create", "category_update", "category_toggle"):
            mutate_category(conn, action, data)
            return
        if action in ("create", "update"):
            mutate_title(conn, action, data)
            return
        if action not in ("settle", "reverse", "cancel"):
            raise ValueError("Ação inválida.")
        row = conn.execute(TITLE_QUERY + " WHERE t.id=?", (int(data["title"]),)).fetchone()
        if not row or row["canceled"]:
            raise ValueError("Lançamento indisponível.")
        if action == "cancel":
            if row["paid"]:
                raise ValueError("Estorne o valor liquidado antes de cancelar.")
            conn.execute("UPDATE titles SET canceled=1 WHERE id=?", (row["id"],))
            return
        amount = cents(data["amount"])
        day = iso(data["day"])
        reference = None
        if action == "settle":
            if amount > row["amount"] - row["paid"]:
                raise ValueError("O valor ultrapassa o saldo em aberto.")
        else:
            original = conn.execute("""
                SELECT m.*, COALESCE((SELECT SUM(r.amount) FROM movements r WHERE r.reversal_of=m.id),0) AS reversed
                FROM movements m WHERE id=? AND title=? AND amount>0
                """, (int(data["movement"]), row["id"])).fetchone()
            if not original or amount > original["amount"] + original["reversed"] or day < original["day"]:
                raise ValueError("Confira o valor disponível para estorno e a data da baixa.")
            reference = original["id"]
            amount = -amount
        conn.execute("INSERT INTO movements(title,amount,day,reversal_of) VALUES (?,?,?,?)",
                     (row["id"],amount,day,reference))

ACCOUNT_TYPES = ("Conta corrente", "Caixinha", "Conta digital", "Poupança", "Cartão")

def mutate_category(conn, action, data):
    if action != "category_create":
        category = conn.execute("SELECT * FROM categories WHERE id=?", (int(data["title"]),)).fetchone()
        if not category:
            raise ValueError("Categoria indisponível.")
        if action == "category_toggle":
            active = data["active"]
            if active not in ("0","1"):
                raise ValueError("Situação inválida.")
            conn.execute("UPDATE categories SET active=? WHERE id=?", (int(active),category["id"]))
            return
        kind = category["kind"]
    else:
        kind = data["kind"]
    name = data["name"].strip()
    if not name or len(name) > 100 or kind not in ("R","P"):
        raise ValueError("Informe o tipo e um nome de até 100 caracteres.")
    try:
        if action == "category_create":
            conn.execute("INSERT INTO categories(kind,name) VALUES (?,?)", (kind,name))
        else:
            conn.execute("UPDATE categories SET name=? WHERE id=?", (name,category["id"]))
    except sqlite3.IntegrityError:
        raise ValueError("Já existe uma categoria com esse nome para o tipo.") from None


def mutate_title(conn, action, data):
    row = None
    if action == "update":
        row = conn.execute(TITLE_QUERY + " WHERE t.id=?", (int(data["title"]),)).fetchone()
        if not row or row["canceled"]:
            raise ValueError("Lançamento indisponível.")
    name, kind = data["name"].strip(), data["kind"]
    notes = data.get("notes","").strip()
    if not name or len(name) > 150 or len(notes) > 1000 or kind not in ("R","P"):
        raise ValueError("Confira o tipo, a descrição e as observações.")
    amount = cents(data["amount"])
    contact_id = int(data["contact_id"]) if data.get("contact_id") else None
    category_id = int(data["category_id"]) if data.get("category_id") else None
    if contact_id is not None:
        contact = conn.execute("SELECT kind,active FROM contacts WHERE id=?", (contact_id,)).fetchone()
        expected = "customer" if kind == "R" else "supplier"
        if not contact or contact["kind"] not in (expected,"both") or not (contact["active"] or row and row["contact_id"]==contact_id):
            raise ValueError("Escolha um cliente para receita ou um fornecedor para despesa.")
    if category_id is not None:
        category = conn.execute("SELECT kind,active FROM categories WHERE id=?", (category_id,)).fetchone()
        if not category or category["kind"]!=kind or not (category["active"] or row and row["category_id"]==category_id):
            raise ValueError("Escolha uma categoria ativa do mesmo tipo do lançamento.")
    values = (kind,name,amount,iso(data["competence"]),iso(data["due"]),contact_id,category_id,notes)
    if row:
        has_history = conn.execute("SELECT 1 FROM movements WHERE title=? LIMIT 1", (row["id"],)).fetchone()
        if row["installment_group"] and amount != row["amount"]:
            raise ValueError("O valor de uma parcela fica fixo para preservar a soma do grupo.")
        if amount < row["paid"]:
            raise ValueError("O valor do lançamento não pode ficar abaixo do total baixado.")
        if has_history and kind != row["kind"]:
            raise ValueError("O tipo do lançamento fica bloqueado após a primeira baixa.")
        conn.execute("""UPDATE titles SET kind=?,name=?,amount=?,competence=?,due=?,
                     contact_id=?,category_id=?,notes=? WHERE id=?""", (*values,row["id"]))
    else:
        count = int(data.get("installments") or 1)
        if not 1 <= count <= 60 or amount < count:
            raise ValueError("Informe de 1 a 60 parcelas com pelo menos um centavo cada.")
        if count == 1:
            conn.execute("""INSERT INTO titles(kind,name,amount,competence,due,contact_id,category_id,notes)
                         VALUES (?,?,?,?,?,?,?,?)""", values)
            return
        anchor = date.fromisoformat(values[4])
        per_installment, remainder = divmod(amount,count)
        group = str(uuid.uuid4())
        for index in range(count):
            year_offset, month_index = divmod(anchor.month - 1 + index,12)
            year, month = anchor.year + year_offset, month_index + 1
            due = date(year,month,min(anchor.day,monthrange(year,month)[1])).isoformat()
            installment = per_installment + (remainder if index==count-1 else 0)
            conn.execute("""INSERT INTO titles(kind,name,amount,competence,due,contact_id,category_id,notes,
                         installment_group,installment_number,installment_count) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                         (kind,name,installment,values[3],due,contact_id,category_id,notes,group,index+1,count))


def mutate_account(conn, action, data):
    if action != "account_create":
        key = int(data["title"])
        if not conn.execute("SELECT id FROM bank_accounts WHERE id=?", (key,)).fetchone():
            raise ValueError("Conta indisponível.")
    if action == "account_toggle":
        active = data["active"]
        if active not in ("0", "1"):
            raise ValueError("Situação inválida.")
        conn.execute("UPDATE bank_accounts SET active=? WHERE id=?", (int(active), key))
        return
    name, institution, branch, number = (data[field].strip() for field in ("name","institution","branch","number"))
    kind = data["account_kind"]
    if not name or max(map(len,(name,institution,branch,number))) > 100 or kind not in ACCOUNT_TYPES:
        raise ValueError("Confira o nome, o tipo e os dados da conta.")
    raw = data["opening"].strip()
    try:
        amount = Decimal(raw.replace(",", ".")) * 100
        if not amount.is_finite() or abs(amount) > 10**13 or amount != amount.to_integral_value():
            raise ValueError()
    except (InvalidOperation, ValueError):
        raise ValueError("Informe um saldo inicial com até duas casas decimais.") from None
    values = (name,institution,kind,branch,number,int(amount),iso(data["opening_day"]))
    if action == "account_create":
        conn.execute("INSERT INTO bank_accounts(name,institution,kind,branch,number,opening,opening_day) VALUES (?,?,?,?,?,?,?)", values)
    else:
        conn.execute("UPDATE bank_accounts SET name=?,institution=?,kind=?,branch=?,number=?,opening=?,opening_day=? WHERE id=?", (*values,key))


CONTACT_KINDS = {"customer":"Cliente", "supplier":"Fornecedor", "both":"Cliente e fornecedor"}

def mutate_contact(conn, action, data):
    key = None
    if action != "contact_create":
        key = int(data["title"])
        existing = conn.execute("SELECT kind FROM contacts WHERE id=?", (key,)).fetchone()
        if not existing:
            raise ValueError("Cadastro indisponível.")
    if action == "contact_toggle":
        active = data["active"]
        if active not in ("0", "1"):
            raise ValueError("Situação inválida.")
        conn.execute("UPDATE contacts SET active=? WHERE id=?", (int(active),key))
        return
    name, trade_name, raw_document, contact_name, email, phone = (
        data[field].strip() for field in ("name","trade_name","document","contact_name","email","phone")
    )
    kind = data.get("contact_kind","customer") if action == "contact_create" else existing["kind"]
    if not name or max(map(len,(name,trade_name,contact_name,email,phone))) > 150 or kind not in CONTACT_KINDS:
        raise ValueError("Confira o nome, o tipo e os dados de contato.")
    document = raw_document.translate(str.maketrans("", "", "./- "))
    if document and (not document.isascii() or not document.isdecimal() or len(document) not in (11,14)):
        raise ValueError("Informe um CPF de 11 dígitos ou um CNPJ de 14 dígitos.")
    if email and (email.count("@") != 1 or any(not part for part in email.split("@")) or any(c.isspace() for c in email)):
        raise ValueError("Informe um e-mail válido.")
    duplicate = conn.execute("SELECT id FROM contacts WHERE document=? AND document<>''", (document,)).fetchone()
    if duplicate and duplicate["id"] != key:
        raise ValueError("Este CPF ou CNPJ já está cadastrado.")
    values = (name,trade_name,kind,document,contact_name,email,phone)
    if key is None:
        conn.execute("INSERT INTO contacts(name,trade_name,kind,document,contact_name,email,phone) VALUES (?,?,?,?,?,?,?)", values)
    else:
        conn.execute("UPDATE contacts SET name=?,trade_name=?,kind=?,document=?,contact_name=?,email=?,phone=? WHERE id=?", (*values,key))


def totals(conn, month):
    dre = conn.execute("""
        SELECT COALESCE(SUM(CASE kind WHEN 'R' THEN amount ELSE -amount END),0)
        FROM titles WHERE canceled=0 AND substr(competence,1,7)=?
        """, (month,)).fetchone()[0]
    cash = conn.execute("""
        SELECT COALESCE(SUM(CASE t.kind WHEN 'R' THEN m.amount ELSE -m.amount END),0)
        FROM movements m JOIN titles t ON t.id=m.title WHERE substr(m.day,1,7)=?
        """, (month,)).fetchone()[0]
    return dre,cash

ASSETS = {
    "/assets/alencial.png": "image/png",
    "/assets/design-system.css": "text/css; charset=utf-8",
    "/assets/open-sans.ttf": "font/ttf",
    "/assets/poppins-600.ttf": "font/ttf",
}

def form(action, body, title="", movement="", view=""):
    return (f'<form method="post"><input type="hidden" name="token" value="{uuid.uuid4()}">'
            f'<input type="hidden" name="action" value="{action}">'
            f'<input type="hidden" name="title" value="{title}">'
            f'<input type="hidden" name="movement" value="{movement}">'
            f'<input type="hidden" name="view" value="{view}">{body}</form>')

def monthly(raw, today):
    try:
        return date.fromisoformat(raw + "-01").isoformat()[:7]
    except ValueError:
        return today[:7]

VIEWS = {
    "home":"Visão financeira", "movements":"Extratos", "ledger":"Entradas e saídas",
    "contacts":"Clientes", "categories":"Categorias", "dre":"DRE", "reports":"Relatórios",
    "settings":"Configurações",
}
LEGACY_VIEWS = {"summary":"home","payables":"ledger","receivables":"ledger","accounts":"movements"}
NAV_GLYPHS = {
    "home":"▥", "movements":"⇄", "ledger":"↕", "contacts":"♙",
    "categories":"◫", "dre":"▤", "reports":"▧", "settings":"⚙",
}
ACCESS_ROLES = {
    "owner": ("Proprietário", "Controle total, níveis de acesso e gestão de administradores."),
    "admin": ("Administrador", "Gerencia equipe e cadastros operacionais."),
    "finance": ("Financeiro", "Gerencia lançamentos, baixas, DRE, extratos e relatórios."),
    "operator": ("Operacional", "Cadastra lançamentos e clientes nos módulos autorizados."),
    "viewer": ("Visualizador", "Consulta as telas e os registros concedidos."),
}

def navigation(view):
    links = "".join(
        f'<a href="/?view={key}" title="{label}" {"aria-current=page" if view==key else ""}>'
        f'<span class="nav-glyph" aria-hidden="true">{NAV_GLYPHS[key]}</span>'
        f'<span class="nav-label">{label}</span></a>' for key,label in VIEWS.items()
    )
    return f'<nav class="sidebar" aria-label="Seções financeiras">{links}</nav>'

def mutate_user(conn,action,data):
    key = None
    if action != "user_create":
        key = int(data["title"])
        row = conn.execute("SELECT * FROM workspace_users WHERE id=?", (key,)).fetchone()
        if not row:
            raise ValueError("Usuário indisponível.")
    if action == "user_toggle":
        active = data["active"]
        if active not in ("0","1"):
            raise ValueError("Situação inválida.")
        role = row["role"]
    else:
        name, email, role = data["name"].strip(), data["email"].strip().lower(), data["role"]
        active = row["active"] if key else 1
        parts = email.split("@")
        if not name or len(name)>150 or len(email)>254 or len(parts)!=2 or not all(parts) or any(c.isspace() for c in email) or role not in ACCESS_ROLES:
            raise ValueError("Confira nome, e-mail e nível de acesso.")
    if key and row["role"]=="owner" and row["active"] and (role!="owner" or not int(active)):
        count = conn.execute("SELECT count(*) FROM workspace_users WHERE active=1 AND role='owner'").fetchone()[0]
        if count == 1:
            raise ValueError("Mantenha pelo menos um proprietário ativo.")
    try:
        if action == "user_toggle":
            conn.execute("UPDATE workspace_users SET active=? WHERE id=?", (int(active),key))
        elif key:
            conn.execute("UPDATE workspace_users SET name=?,email=?,role=? WHERE id=?", (name,email,role,key))
        else:
            conn.execute("INSERT INTO workspace_users(name,email,role) VALUES (?,?,?)", (name,email,role))
    except sqlite3.IntegrityError:
        raise ValueError("Este e-mail já foi cadastrado.") from None


def settings_page(conn):
    def fields(row=None):
        name = escape(row["name"]) if row else ""
        email = escape(row["email"]) if row else ""
        roles = "".join(
            f'<option value="{key}" {"selected" if row and row["role"]==key else ""}>{label}</option>'
            for key,(label,_) in ACCESS_ROLES.items()
        )
        return (f'<label>Nome<input name="name" required maxlength="150" value="{name}"></label>'
                f'<label>E-mail<input type="email" name="email" required maxlength="254" value="{email}"></label>'
                f'<label>Nível de acesso<select name="role">{roles}</select></label><button>Salvar usuário</button>')
    items=[]
    for row in conn.execute("SELECT * FROM workspace_users ORDER BY name,id"):
        key=row["id"]
        label=ACCESS_ROLES[row["role"]][0]
        edit=form("user_update",fields(row),key,view="settings")
        active=0 if row["active"] else 1
        toggle=form("user_toggle",f'<input type="hidden" name="active" value="{active}">'
                    f'<button>{"Reativar" if active else "Inativar"}</button>',key,view="settings")
        items.append(f'<article><h2>{escape(row["name"])}</h2><p>{escape(row["email"])} · {label} · '
                     f'{"Ativo" if row["active"] else "Inativo"}</p><details><summary>Gerenciar</summary>{edit}{toggle}</details></article>')
    matrix="".join(f'<tr><th scope="row">{label}</th><td>{description}</td></tr>' for label,description in ACCESS_ROLES.values())
    return ('<section><h2>Usuários</h2><p>Os níveis são cadastrados nesta versão local. A aplicação de permissões depende da autenticação.</p>'
            +form("user_create",fields(),view="settings")+'</section>'
            +("".join(items) or '<p>Nenhum usuário cadastrado.</p>')
            +'<section><h2>Níveis de acesso</h2><div class="table-wrap"><table><thead><tr><th>Perfil</th><th>Escopo previsto</th></tr></thead><tbody>'
            +matrix+'</tbody></table></div></section>')


def account_fields(row, today):
    def value(field, default=""):
        return escape(str(row[field])) if row else default
    options = "".join(f'<option {"selected" if row and row["kind"]==kind else ""}>{kind}</option>'
                      for kind in ACCOUNT_TYPES)
    opening = f'{Decimal(row["opening"])/100:.2f}' if row else "0,00"
    return f"""
      <label>Nome da conta<input name="name" required maxlength="100" value="{value('name')}"></label>
      <label>Instituição<input name="institution" maxlength="100" value="{value('institution')}"></label>
      <label>Tipo<select name="account_kind">{options}</select></label>
      <label>Agência<input name="branch" maxlength="100" value="{value('branch')}"></label>
      <label>Número da conta<input name="number" maxlength="100" value="{value('number')}"></label>
      <label>Saldo inicial<input required name="opening" inputmode="decimal" value="{opening}"></label>
      <label>Data do saldo inicial<input required name="opening_day" type="date" value="{value('opening_day',today)}"></label>
      <button>Salvar conta</button>"""

def accounts_page(conn, today):
    records = conn.execute("SELECT * FROM bank_accounts ORDER BY active DESC,name,id").fetchall()
    rows = []
    for row in records:
        key = row["id"]
        edit = form("account_update",account_fields(row,today),key,view="accounts")
        next_active = 0 if row["active"] else 1
        toggle = form("account_toggle",f'<input type="hidden" name="active" value="{next_active}">'
                      f'<button>{"Reativar" if next_active else "Inativar"}</button>',key,view="accounts")
        rows.append(f'<tr><td><strong>{escape(row["name"])}</strong></td><td>{escape(row["institution"]) or "—"}</td>'
                    f'<td>{escape(row["kind"])}</td><td>{escape(row["branch"]) or "—"}</td>'
                    f'<td>{escape(row["number"]) or "—"}</td><td>{money(row["opening"])}</td>'
                    f'<td>{row["opening_day"]}</td><td>{"Ativa" if row["active"] else "Inativa"}</td>'
                    f'<td><details><summary>Editar</summary>{edit}{toggle}</details></td></tr>')
    table = ('<div class="table-wrap" tabindex="0" aria-label="Lista de contas"><table><thead><tr>'
             + "".join(f'<th scope="col">{x}</th>' for x in ("Conta","Instituição","Tipo","Agência","Número","Saldo inicial","Data","Situação","Ações"))
             + '</tr></thead><tbody>' + "".join(rows) + '</tbody></table></div>') if rows else '<p>Nenhuma conta cadastrada.</p>'
    create=form("account_create",account_fields(None,today),view="accounts")
    return f'<p class="intro">Cadastre contas manuais e seus saldos de abertura.</p><section><h2>Nova conta</h2>{create}</section><section><h2>Contas cadastradas</h2>{table}</section>'

def contact_fields(row=None):
    fields = (
        ("Nome ou razão social","name","text",True),
        ("Nome fantasia","trade_name","text",False),
        ("CPF ou CNPJ","document","text",False),
        ("Pessoa de contato","contact_name","text",False),
        ("E-mail","email","email",False),
        ("Telefone","phone","tel",False),
    )
    inputs = []
    for label, field, input_type, required in fields:
        value = escape(row[field]) if row else ""
        inputs.append(f'<label>{label}<input name="{field}" type="{input_type}" maxlength="150" '
                      f'value="{value}" {"required" if required else ""}></label>')
    return "".join(inputs) + '<button>Salvar cliente</button>'


def contacts_page(conn, query, show_create=False):
    search = query.get("q",[""])[0].strip()
    active = query.get("active",[""])[0]
    records = conn.execute("SELECT * FROM contacts WHERE kind IN ('customer','both') ORDER BY active DESC,name COLLATE NOCASE,id").fetchall()
    rows = []
    for row in records:
        if active in ("0","1") and int(active) != row["active"]:
            continue
        searchable = ("name","trade_name","document","contact_name","email","phone")
        if search and not any(search.casefold() in row[field].casefold() for field in searchable):
            continue
        key = row["id"]
        edit = form("contact_update",contact_fields(row),key,view="contacts")
        next_active = 0 if row["active"] else 1
        toggle = form("contact_toggle",f'<input type="hidden" name="active" value="{next_active}">'
                      f'<button>{"Reativar" if next_active else "Inativar"}</button>',key,view="contacts")
        values = (row["name"],row["trade_name"],row["document"],
                  row["contact_name"],row["email"],row["phone"],"Ativo" if row["active"] else "Inativo")
        cells = "".join(f'<td>{escape(value) or "—"}</td>' for value in values)
        rows.append(f'<tr>{cells}<td><details><summary>Editar</summary>{edit}{toggle}</details></td></tr>')
    filters = f"""<form method="get"><input type="hidden" name="view" value="contacts">
      <label>Buscar cadastro<input name="q" value="{escape(search)}" type="search"></label>
      <label>Situação<select name="active"><option value="">Todas</option>
      <option value="1" {"selected" if active=="1" else ""}>Ativos</option>
      <option value="0" {"selected" if active=="0" else ""}>Inativos</option></select></label>
      <button>Filtrar</button><a href="/?view=contacts">Limpar</a></form>"""
    create = form("contact_create",contact_fields(),view="contacts")
    create_panel = f'<section><details {"open" if show_create else ""}><summary>Novo cliente</summary>{create}</details></section>'
    if not rows:
        return create_panel + filters + '<section><p>Nenhum cadastro encontrado.</p></section>'
    headings = ("Nome ou razão social","Nome fantasia","CPF ou CNPJ","Contato","E-mail","Telefone","Situação","Ações")
    table = ('<div class="table-wrap" tabindex="0" aria-label="Cadastros"><table><thead><tr>'
             + "".join(f'<th scope="col">{label}</th>' for label in headings)
             + '</tr></thead><tbody>' + "".join(rows) + '</tbody></table></div>')
    return create_panel + filters + f'<section><h2>Cadastros</h2>{table}<p>{len(rows)} registro(s)</p></section>'


def movements_page(conn, month):
    movements = conn.execute("""
        SELECT m.day,m.amount,t.name,t.kind FROM movements m JOIN titles t ON t.id=m.title
        WHERE substr(m.day,1,7)=? ORDER BY m.day DESC,m.id DESC
        """, (month,)).fetchall()
    if not movements:
        return '<section><h2>Histórico de baixas e estornos</h2><p>Nenhuma movimentação registrada.</p></section>'
    rows = []
    for m in movements:
        signed = m["amount"] if m["kind"]=="R" else -m["amount"]
        rows.append(f'<tr><td>{m["day"]}</td><td>{escape(m["name"])}</td>'
                    f'<td>{"Baixa" if m["amount"]>0 else "Estorno"}</td><td>{money(signed)}</td></tr>')
    return ('<section><h2>Histórico de baixas e estornos</h2><div class="table-wrap"><table><thead>'
            '<tr><th>Data</th><th>Lançamento</th><th>Operação</th><th>Caixa</th></tr></thead><tbody>'
            + "".join(rows) + '</tbody></table></div></section>')

def title_fields(row, kind, today, contacts, categories):
    def field_value(field, default=""):
        return escape(str(row[field])) if row else default
    contact_id = row["contact_id"] if row else None
    category_id = row["category_id"] if row else None
    contact_options = "".join(
        f'<option value="{item["id"]}" {"selected" if item["id"]==contact_id else ""}>'
        f'{escape(item["name"])} · {CONTACT_KINDS[item["kind"]]}</option>'
        for item in contacts if item["active"] or item["id"]==contact_id
    )
    category_options = "".join(
        f'<option value="{item["id"]}" {"selected" if item["id"]==category_id else ""}>'
        f'{escape(item["name"])} · {"Receita" if item["kind"]=="R" else "Despesa"}</option>'
        for item in categories if item["active"] or item["id"]==category_id
    )
    amount = f'{Decimal(row["amount"])/100:.2f}' if row else ""
    installments = '' if row else '<label>Parcelas mensais<input name="installments" type="number" min="1" max="60" value="1" required></label>'
    return f"""
      <label>Tipo<select name="kind"><option value="R" {"selected" if kind=="R" else ""}>Receita</option><option value="P" {"selected" if kind=="P" else ""}>Despesa</option></select></label>
      <label>Descrição<input name="name" required maxlength="150" value="{field_value('name')}"></label>
      <label>Valor em reais<input name="amount" required inputmode="decimal" value="{amount}"></label>
      <label>Vencimento<input name="due" type="date" required value="{field_value('due',today)}"></label>
      <details class="advanced-fields" {"open" if row else ""}><summary>Categoria, cliente, parcelas e outros detalhes</summary>
      <div class="field-grid">
      <label>Data de referência<input name="competence" type="date" required value="{field_value('competence',today)}"></label>
      <label>Cliente ou fornecedor<select name="contact_id"><option value="">Sem vínculo</option>{contact_options}</select></label>
      <label>Categoria<select name="category_id"><option value="">Sem categoria</option>{category_options}</select></label>
      <label>Observações<input name="notes" maxlength="1000" value="{field_value('notes')}"></label>
      {installments}</div></details><button>{"Salvar edição" if row else "Salvar lançamento"}</button>"""


def categories_page(categories):
    fields = '<label>Nome<input name="name" required maxlength="100"></label>'
    kind = '<label>Tipo<select name="kind"><option value="R">Receita</option><option value="P">Despesa</option></select></label>'
    create = form("category_create",fields+kind+"<button>Cadastrar categoria</button>",view="categories")
    rows = []
    for row in categories:
        key = row["id"]
        label = "Receita" if row["kind"] == "R" else "Despesa"
        status_name = "Ativa" if row["active"] else "Arquivada"
        edit = form("category_update",f'<label>Nome<input name="name" required maxlength="100" value="{escape(row["name"])}"></label><button>Salvar nome</button>',key,view="categories")
        active = 0 if row["active"] else 1
        toggle = form("category_toggle",f'<input type="hidden" name="active" value="{active}"><button>{"Reativar" if active else "Arquivar"}</button>',key,view="categories")
        rows.append(f'<article><h2>{escape(row["name"])}</h2><p>{label} · {status_name}</p><details><summary>Gerenciar categoria</summary>{edit}{toggle}</details></article>')
    return "<section><h2>Nova categoria</h2>"+create+"</section>"+("".join(rows) or "<p>Nenhuma categoria cadastrada.</p>")


def period_filter(view,month):
    return f"""<form method="get" class="period-filter"><input type="hidden" name="view" value="{view}">
      <label>Período<input type="month" name="month" required value="{month}"></label>
      <button>Aplicar filtro</button></form>"""

def category_totals(conn,month):
    return conn.execute("""
        SELECT t.kind, COALESCE(g.name,'Sem categoria') AS label, SUM(t.amount) AS total
        FROM titles t LEFT JOIN categories g ON g.id=t.category_id
        WHERE t.canceled=0 AND substr(t.competence,1,7)=?
        GROUP BY t.kind,t.category_id ORDER BY total DESC,label
        """,(month,)).fetchall()

def bars(items):
    if not items or not any(amount for _,amount,_ in items):
        return '<p>Sem valores registrados no período.</p>'
    peak=max(abs(amount) for _,amount,_ in items)
    return '<div class="chart-bars">' + "".join(
        f'<div class="chart-row"><span>{escape(label)}</span><strong>{money(amount)}</strong>'
        f'<div class="chart-track" aria-hidden="true"><div class="chart-fill {tone}" '
        f'style="--bar-width:{abs(amount)*100/peak:.2f}%"></div></div></div>'
        for label,amount,tone in items
    ) + '</div>'

MONTH_LABELS = ("Jan","Fev","Mar","Abr","Mai","Jun","Jul","Ago","Set","Out","Nov","Dez")

def cash_history(conn, month):
    selected = date.fromisoformat(month+"-01")
    month_index = selected.year*12+selected.month-1
    periods = []
    for offset in range(5,-1,-1):
        year, index = divmod(month_index-offset,12)
        if year >= 1:
            periods.append((f"{year:04d}-{index+1:02d}",f"{MONTH_LABELS[index]}/{year%100:02d}"))
    rows = conn.execute("""
        SELECT substr(m.day,1,7) period,t.kind,SUM(m.amount) total
        FROM movements m JOIN titles t ON t.id=m.title
        WHERE substr(m.day,1,7) BETWEEN ? AND ? GROUP BY period,t.kind
        """,(periods[0][0],month)).fetchall()
    values = {(r["period"],r["kind"]):r["total"] for r in rows}
    if not rows:
        return ""
    points = [(label,values.get((key,"R"),0),values.get((key,"P"),0)) for key,label in periods]
    peak = max(1,*(abs(value) for _,received,paid in points for value in (received,paid)))
    chart = []
    for label,received,paid in points:
        pair = "".join(
            f'<span class="cash-column {tone} {"below" if value<0 else ""}" style="--height:{abs(value)*100/peak:.1f}%"></span>'
            for tone,value in (("positive",received),("negative",paid))
        )
        chart.append(f'<div class="cash-period"><div class="cash-pair">{pair}</div><span>{label}</span></div>')
    details = "".join(f'<tr><th scope="row">{label}</th><td>{money(r)}</td><td>{money(p)}</td></tr>' for label,r,p in points)
    return ('<section class="cash-history"><h2>Dinheiro que entrou e saiu nos últimos 6 meses</h2>'
            '<p>Valores confirmados, já descontados os estornos.</p>'
            '<div class="chart-legend"><span class="positive">Recebido</span><span class="negative">Pago</span></div>'
            '<div class="cash-chart" aria-hidden="true">'+''.join(chart)+'</div>'
            '<details><summary>Ver valores mês a mês</summary><div class="table-wrap"><table><thead>'
            '<tr><th>Mês</th><th>Recebido</th><th>Pago</th></tr></thead><tbody>'+details+'</tbody></table></div></details></section>')

ENTRY_ACTIONS = ('<div class="quick-entry"><a class="shortcut" href="/?view=ledger&new=R#novo-lancamento">+ Nova entrada</a>'
                 '<a class="shortcut secondary" href="/?view=ledger&new=P#novo-lancamento">+ Nova saída</a></div>')

def dashboard_page(conn,month,titles,today):
    categories=category_totals(conn,month)
    movement=conn.execute("""
        SELECT t.kind,SUM(m.amount) AS total FROM movements m JOIN titles t ON t.id=m.title
        WHERE substr(m.day,1,7)=? GROUP BY t.kind
        """,(month,)).fetchall()
    cash={r["kind"]:r["total"] for r in movement}
    pending=[r for r in titles if not r["canceled"] and r["amount"]>r["paid"] and r["due"].startswith(month)]
    opened={kind:sum(r["amount"]-r["paid"] for r in pending if r["kind"]==kind) for kind in ("R","P")}
    cards = "".join(
        f'<section class="metric-card {tone}"><small>{label}</small><strong class="metric">{money(amount)}</strong>'
        f'<a href="{target}">{action}</a></section>'
        for label,amount,tone,target,action in (
            ("Recebido no mês",cash.get("R",0),"positive",f"/?view=movements&month={month}","Ver extrato"),
            ("Pago no mês",cash.get("P",0),"negative",f"/?view=movements&month={month}","Ver extrato"),
            ("Ainda a receber",opened["R"],"positive",f"/?view=ledger&kind=R&state=open&month={month}","Ver o que falta receber"),
            ("Ainda a pagar",opened["P"],"negative",f"/?view=ledger&kind=P&state=open&month={month}","Ver o que falta pagar"),
        )
    )
    controls='<div class="dashboard-controls">'+period_filter("home",month)+ENTRY_ACTIONS+'</div>'
    history=cash_history(conn,month)
    if not categories and not pending and not movement and not history:
        return (controls+'<section class="start-panel"><h2>Seu painel começa com um lançamento</h2>'
                '<p>Escolha <strong>Nova entrada</strong> para registrar dinheiro a receber ou <strong>Nova saída</strong> para registrar uma despesa. '
                'Depois, confirme quando o dinheiro entrar ou sair. Os gráficos serão preenchidos a partir desses registros.</p>'
                '<a href="/?view=ledger">Ver entradas e saídas</a></section>')
    sections=[]
    if categories:
        recorded = [(label,sum(r["total"] for r in categories if r["kind"]==kind),tone)
                    for kind,label,tone in (("R","Receitas registradas","positive"),("P","Despesas registradas","negative"))]
        sections.append('<section><h2>Receitas e despesas registradas</h2>'
                        '<p>Pela data de referência de cada lançamento.</p>'+bars(recorded)+'</section>')
    spending=[(r["label"],r["total"],"negative") for r in categories if r["kind"]=="P"]
    if spending:
        sections.append('<section><h2>Onde estão suas despesas</h2><p>Pela data de referência da despesa.</p>'+bars(spending)+'</section>')
    if pending:
        due=[]
        for kind,label,tone in (("R","A receber","positive"),("P","A pagar","negative")):
            for overdue,bucket in ((True,"vencido"),(False,"no prazo")):
                amount=sum(r["amount"]-r["paid"] for r in pending if r["kind"]==kind and (r["due"]<today)==overdue)
                if amount:
                    due.append((f"{label} · {bucket}",amount,tone))
        sections.append('<section><h2>Contas que ainda precisam de atenção</h2>'+bars(due)+'</section>')
    return (controls+f'<div class="grid">{cards}</div>'+history
            +('<div class="dashboard-charts">'+''.join(sections)+'</div>' if sections else '')
            +f'<p><a href="/?view=dre&month={month}">Ver receitas, despesas e resultado na DRE</a></p>')

def dre_page(conn,month):
    categories=category_totals(conn,month)
    groups=[("R","Receitas"),("P","Despesas")]
    if not categories:
        return period_filter("dre",month)+'<section><p>Nenhum lançamento por competência no período.</p></section>'
    result=0
    rows=[]
    for kind,label in groups:
        selected=[r for r in categories if r["kind"]==kind]
        subtotal=sum(r["total"] for r in selected)
        sign=1 if kind=="R" else -1
        result+=subtotal*sign
        rows.append(f'<tr><th scope="row">{label}</th><td><strong>{money(subtotal*sign)}</strong></td></tr>')
        rows.extend(f'<tr><td>{escape(r["label"])}</td><td>{money(r["total"]*sign)}</td></tr>' for r in selected)
    return (period_filter("dre",month)+'<section><h2>Resultado gerencial por competência</h2>'
            '<div class="table-wrap"><table><thead><tr><th>Grupo ou categoria</th><th>Valor</th></tr></thead><tbody>'
            +''.join(rows)+f'</tbody><tfoot><tr><th scope="row">Resultado</th><td><strong>{money(result)}</strong></td></tr></tfoot></table></div></section>')

def report_rows(conn,month,report):
    if report=="dre":
        rows=category_totals(conn,month)
        yield ("Tipo","Categoria","Valor em reais")
        for row in rows:
            positive=row["kind"]=="R"
            yield ("Receita" if positive else "Despesa",row["label"],Decimal(row["total"]*(1 if positive else -1))/100)
    else:
        yield ("Data","Descrição","Operação","Caixa em reais")
        for row in conn.execute("""
            SELECT m.day,t.name,m.amount,t.kind FROM movements m JOIN titles t ON t.id=m.title
            WHERE substr(m.day,1,7)=? ORDER BY m.day,m.id
            """,(month,)):
            yield (row["day"],row["name"],"Baixa" if row["amount"]>0 else "Estorno",
                   Decimal(row["amount"]*(1 if row["kind"]=="R" else -1))/100)

def report_csv(conn,month,report):
    stream=StringIO(newline="")
    writer=csv.writer(stream,delimiter=";")
    for row in report_rows(conn,month,report):
        safe=[]
        for item in row:
            if isinstance(item,Decimal):
                item=f"{item:.2f}".replace(".",",")
            elif item.lstrip().startswith(("=","+","-","@")) or item.startswith(("\t","\r","\n")):
                item="'"+item
            safe.append(item)
        writer.writerow(safe)
    return stream.getvalue().encode("utf-8-sig")

def reports_page(month):
    links="".join(f'<section><h2>{label}</h2><p>{description}</p><a class="shortcut" href="/export?'
                  f'{urlencode({"month":month,"report":key})}">Baixar CSV</a></section>'
                  for key,label,description in (
                      ("dre","DRE por categoria","Receitas e despesas registradas por competência."),
                      ("cash","Extrato financeiro","Baixas e estornos registrados no período.")))
    return period_filter("reports",month)+f'<div class="grid">{links}</div>'


def render(conn, query, error=""):
    today = date.today().isoformat()
    month = monthly(query.get("month", [""])[0], today)
    requested_view = query.get("view", ["home"])[0]
    view = LEGACY_VIEWS.get(requested_view,requested_view)
    if view not in VIEWS:
        view = "home"
    kind = {"payables":"P","receivables":"R"}.get(requested_view,query.get("kind", [""])[0])
    requested_entry = query.get("new",[""])[0]
    default_kind = requested_entry if requested_entry in ("R","P") else "P" if kind=="P" else "R"
    open_only = query.get("state",[""])[0] == "open"
    titles = conn.execute(TITLE_QUERY + " ORDER BY t.due,t.id DESC").fetchall()
    contacts = conn.execute("SELECT * FROM contacts ORDER BY name").fetchall()
    categories = conn.execute("SELECT * FROM categories ORDER BY name").fetchall()
    create = form("create",title_fields(None,default_kind,today,contacts,categories),view=view)
    inputs = f'<label>Valor<input required name="amount" inputmode="decimal"></label><label>Data<input required type="date" name="day" value="{today}"></label>'
    rows = []
    for row in titles:
        if kind in ("R","P") and row["kind"] != kind:
            continue
        if view=="ledger" and query.get("month") and not row["due"].startswith(month):
            continue
        if open_only and (row["canceled"] or row["paid"] == row["amount"]):
            continue
        key = row["id"]
        actions = []
        if not row["canceled"]:
            edit = form("update",title_fields(row,row["kind"],today,contacts,categories),key,view=view)
            actions.append(f'<details><summary>Editar lançamento</summary>{edit}</details>')
            if row["paid"] < row["amount"]:
                confirmation = "Confirmar recebimento" if row["kind"]=="R" else "Confirmar pagamento"
                due_amount = f'{Decimal(row["amount"]-row["paid"])/100:.2f}'
                settlement_fields = inputs.replace('inputmode="decimal"',f'inputmode="decimal" value="{due_amount}"',1)
                action = form("settle",settlement_fields+f"<button>{confirmation}</button>",key,view=view)
                prompt = "Recebi" if row["kind"]=="R" else "Paguei"
                actions.insert(0,f'<details class="primary-disclosure"><summary>{prompt}</summary>{action}</details>')
            if not row["paid"]:
                actions.append('<details><summary>Cancelar lançamento</summary>'+
                               form("cancel","<button>Confirmar cancelamento</button>",key,view=view)+"</details>")
        history = []
        for m in conn.execute("SELECT * FROM movements WHERE title=? ORDER BY day,id",(key,)):
            label = "Baixa" if m["amount"] > 0 else "Estorno"
            item = f'{label} · {m["day"]} · {money(abs(m["amount"]))}'
            if m["amount"] > 0 and not row["canceled"]:
                remaining = m["amount"] + conn.execute("SELECT COALESCE(SUM(amount),0) FROM movements WHERE reversal_of=?",(m["id"],)).fetchone()[0]
                if remaining:
                    item += form("reverse", inputs+"<button>Estornar</button>",key,m["id"],view=view)
            history.append("<li>"+item+"</li>")
        if history:
            actions.append("<details><summary>Histórico de pagamentos e recebimentos</summary><ul>"+"".join(history)+"</ul></details>")
        label = "Receita" if row["kind"]=="R" else "Despesa"
        if row["installment_count"]:
            label += f' · Parcela {row["installment_number"]}/{row["installment_count"]}'
        balance = 0 if row["canceled"] else row["amount"]-row["paid"]
        extra = " · ".join(escape(row[field]) for field in ("contact_name","category_name") if row[field])
        detail = (f"<p>{extra}</p>" if extra else "") + (f'<p>{escape(row["notes"])}</p>' if row["notes"] else "")
        rows.append(f'<article><div class="row"><h2>{escape(row["name"])}</h2><strong>{money(row["amount"])}</strong></div>'
                    f'<p>{label} · {status(row,today)} · vence em {row["due"]} · saldo em aberto {money(balance)}</p>'
                    +detail+"".join(actions)+"</article>")
    notice = f'<p class="notice" role="alert">{escape(error)}</p>' if error else ""
    if "saved" in query:
        notice = '<p role="status">Operação registrada.</p>'
    ledger_filter = f"""<form method="get"><input type="hidden" name="view" value="ledger">
      <label>Tipo<select name="kind"><option value="">Todos</option>
      <option value="R" {'selected' if kind=='R' else ''}>Entradas</option>
      <option value="P" {'selected' if kind=='P' else ''}>Saídas</option></select></label>
      <label>Mês do vencimento<input type="month" name="month" value="{month if query.get('month') else ''}"></label>
      <label>Situação<select name="state"><option value="">Tudo</option>
      <option value="open" {'selected' if open_only else ''}>Só pendentes</option></select></label><button>Filtrar</button></form>"""
    if view == "home":
        content=dashboard_page(conn,month,titles,today)
    elif view == "ledger":
        compose = ""
        if requested_entry in ("R","P") or error:
            label = "Nova saída" if default_kind=="P" else "Nova entrada"
            compose = f'<section id="novo-lancamento"><h2>{label}</h2><p>Salve a conta agora. Quando o dinheiro entrar ou sair, localize a conta e escolha Recebi ou Paguei.</p>{create}</section>'
        content=(ENTRY_ACTIONS + compose + ledger_filter + '<h2>Lançamentos</h2>'
                 + ("".join(rows) or '<section><p>Nenhum lançamento nesta visão.</p></section>'))
    elif view == "categories":
        content=categories_page(categories)
    elif view == "contacts":
        content=contacts_page(conn,query,show_create=bool(error))
    elif view == "movements":
        content=period_filter(view,month)+movements_page(conn,month)
    elif view == "dre":
        content=dre_page(conn,month)
    elif view == "reports":
        content=reports_page(month)
    else:
        content=settings_page(conn)
    heading=VIEWS[view]
    sidebar = navigation(view)
    return f"""<!doctype html><html lang="pt-BR"><meta charset="utf-8">
      <meta name="viewport" content="width=device-width,initial-scale=1"><title>Finance OS</title>
      <link rel="stylesheet" href="/assets/design-system.css">
      <body><a class="skip-link" href="#workspace">Ir para o conteúdo</a>
      <header class="topbar">
        <a class="brand" href="/?view=home" aria-label="Alencial, início do Finance OS"><img class="brand-logo" src="/assets/alencial.png" alt="Alencial Growth Marketing"></a>
        <nav class="topbar-tools" aria-label="Atalhos financeiros">
          <a class="topbar-link" href="/?view=home" aria-label="Abrir visão financeira" title="Visão financeira"><span aria-hidden="true">▥</span></a>
          <a class="topbar-link" href="/?view=movements" aria-label="Abrir extratos" title="Extratos"><span aria-hidden="true">⇄</span></a>
          <a class="topbar-link" href="/?view=settings" aria-label="Abrir configurações" title="Configurações"><span aria-hidden="true">▤</span></a>
        </nav>
      </header>
      <div class="app-shell">{sidebar}
        <div class="workspace">
          <main id="workspace" tabindex="-1"><h1>{heading}</h1>{notice}{content}</main>
        </div>
      </div></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def page(self, query, error="", code=200):
        with database(DB) as conn:
            body = render(conn,query,error).encode()
        self.send_response(code)
        self.send_header("Content-Type","text/html; charset=utf-8")
        self.send_header("Content-Length",str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/export":
            params=parse_qs(url.query)
            report=params.get("report",[""])[0]
            if report not in ("dre","cash"):
                self.send_error(404)
                return
            month=monthly(params.get("month",[""])[0],date.today().isoformat())
            with database(DB) as conn:
                body=report_csv(conn,month,report)
            self.send_response(200)
            self.send_header("Content-Type","text/csv; charset=utf-8")
            self.send_header("Content-Disposition",f'attachment; filename="{report}-{month}.csv"')
            self.send_header("Content-Length",str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if url.path in ASSETS:
            asset = Path(__file__).parent / "assets" / url.path.rsplit("/", 1)[1]
            body = asset.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ASSETS[url.path])
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if url.path != "/":
            self.send_error(404)
            return
        self.page(parse_qs(url.query))

    def do_POST(self):
        if self.path != "/":
            self.send_error(404)
            return
        if self.headers.get("Origin") != f"http://{self.headers.get('Host')}":
            self.send_error(403)
            return
        query = {}
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError("Formulário inválido.")
            data = {key:val[0] for key,val in parse_qs(self.rfile.read(length).decode(),keep_blank_values=True).items()}
            view = data.get("view")
            query = {"view":[view]} if view in VIEWS else {}
            if data.get("action")=="create" and data.get("kind") in ("R","P"):
                query["new"]=[data["kind"]]
            mutate(DB,data)
        except RequestConflict as exc:
            self.page(query,str(exc),409)
            return
        except (KeyError, ValueError) as exc:
            self.page(query,str(exc) if isinstance(exc,ValueError) else "Formulário incompleto.",400)
            return
        self.send_response(303)
        self.send_header("Location","/?saved=1" + (f"&view={view}" if view in VIEWS else ""))
        self.end_headers()

if __name__ == "__main__":
    with database(DB) as connection:
        initialize(connection)
    port = int(os.environ.get("FINANCE_OS_PORT", "8765"))
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(f"Finance OS em http://127.0.0.1:{port}", flush=True)
        server.serve_forever()


