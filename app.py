"""
ETAPA 3 - Aplicacao Flask para consultar a agenda, medicos, pacientes e consultas.

Antes de executar:
    python gerar_csv.py
    python criar_banco.py

Executar:
    python app.py        (abre na primeira porta livre a partir de 5000)

Rotas:
    /                      Agenda do dia (?data=AAAA-MM-DD) e resumo das tabelas
    /especialidades        Tabela especialidades
    /medicos               Tabela medicos (filtros: especialidade, nome/CRM)
    /medico/<id_medico>    Ficha do medico e suas consultas
    /pacientes             Tabela pacientes (filtro: nome/e-mail)
    /paciente/<id>         Ficha do paciente e historico de consultas
    /consultas             Tabela consultas (filtros: status, medico, dia)
    /consulta/<id>         Detalhe da consulta
"""
import os
import socket
import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta

from flask import Flask, abort, g, render_template, request
from werkzeug.exceptions import NotFound

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "clinica.db")

# Eixo da agenda do dia: das 8h as 18h, consultas de 30 minutos, almoco das 12h as 13h
HORA_INICIO, HORA_FIM = 8, 18
DURACAO_MIN = 30
ALMOCO = (12, 13)

STATUS = ["agendada", "confirmada", "realizada", "cancelada", "faltou"]
DIAS_SEMANA = ["segunda-feira", "terça-feira", "quarta-feira", "quinta-feira",
               "sexta-feira", "sábado", "domingo"]

# (endpoint, secao do menu, rotulo, tabela no banco)
TABELAS = [
    ("listar_especialidades", "especialidades", "Especialidades", "especialidades"),
    ("listar_medicos", "medicos", "Médicos", "medicos"),
    ("listar_pacientes", "pacientes", "Pacientes", "pacientes"),
    ("listar_consultas", "consultas", "Consultas", "consultas"),
]

app = Flask(__name__)


# ---------------------------------------------------------------------------
# Banco de dados: uma conexao por requisicao
# ---------------------------------------------------------------------------
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row  # acesso as colunas pelo nome
    return g.db


@app.teardown_appcontext
def fechar_db(_erro=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def consultar(sql, params=(), um=False):
    cursor = get_db().execute(sql, params)
    return cursor.fetchone() if um else cursor.fetchall()


def contar(tabela):
    # 'tabela' vem sempre das constantes do programa, nunca do usuario
    return consultar(f"SELECT COUNT(*) AS n FROM {tabela}", um=True)["n"]


def nao_encontrado(mensagem):
    abort(404, description=mensagem)


def data_valida(texto):
    """Devolve 'AAAA-MM-DD' se o texto for uma data valida; senao, string vazia."""
    try:
        return date.fromisoformat(texto).isoformat()
    except ValueError:
        return ""


# ---------------------------------------------------------------------------
# Filtros Jinja2
# ---------------------------------------------------------------------------
@app.template_filter("reais")
def reais(valor):
    """1234.5 -> R$ 1.234,50"""
    if valor is None:
        return "—"
    texto = f"{abs(valor):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{'-' if valor < 0 else ''}R$ {texto}"


def para_data(valor):
    """Aceita um date ou um texto 'DD/MM/AAAA' (com ou sem hora) e devolve um date."""
    if isinstance(valor, str):
        return datetime.strptime(valor[:10], "%d/%m/%Y").date()
    return valor


@app.template_filter("data_br")
def data_br(valor):
    """date (ou texto 'DD/MM/AAAA') -> 03/12/2026"""
    if valor is None:
        return "—"
    return para_data(valor).strftime("%d/%m/%Y")


@app.template_filter("idade")
def idade(nascimento):
    """'DD/MM/AAAA' -> idade em anos completos, hoje."""
    nasc = para_data(nascimento)
    hoje = date.today()
    return hoje.year - nasc.year - ((hoje.month, hoje.day) < (nasc.month, nasc.day))


@app.template_filter("dia_semana")
def dia_semana(valor):
    return DIAS_SEMANA[para_data(valor).weekday()]


# ---------------------------------------------------------------------------
# Menu lateral (disponivel em todos os templates) e pagina de erro
# ---------------------------------------------------------------------------
@app.context_processor
def injetar_menu():
    return {
        "tabelas": [
            {"endpoint": ep, "secao": secao, "rotulo": rotulo, "tabela": tabela,
             "total": contar(tabela)}
            for ep, secao, rotulo, tabela in TABELAS
        ]
    }


@app.errorhandler(404)
def pagina_404(erro):
    mensagem = "Página não encontrada."
    if erro.description != NotFound.description:
        mensagem = erro.description
    return render_template("erro.html", mensagem=mensagem), 404


# ---------------------------------------------------------------------------
# Agenda do dia
# ---------------------------------------------------------------------------
def dia_da_agenda(texto):
    """Interpreta ?data=. Sem data valida: hoje, ou o dia com consultas mais proximo."""
    if data_valida(texto):
        return date.fromisoformat(texto)

    hoje = date.today().isoformat()
    tem_hoje = consultar("SELECT 1 FROM v_consulta WHERE data_iso = ? LIMIT 1", (hoje,), um=True)
    if tem_hoje:
        return date.today()

    proximo = consultar("SELECT MIN(data_iso) AS d FROM v_consulta WHERE data_iso >= ?",
                        (hoje,), um=True)["d"]
    if proximo:
        return date.fromisoformat(proximo)

    ultimo = consultar("SELECT MAX(data_iso) AS d FROM v_consulta", um=True)["d"]
    return date.fromisoformat(ultimo) if ultimo else date.today()


def eixo_do_dia():
    """Posicao (em %) de cada hora cheia e da faixa de almoco sobre o eixo 8h-18h."""
    total = (HORA_FIM - HORA_INICIO) * 60
    return {
        "horas": [
            {"pos": round((h - HORA_INICIO) * 60 / total * 100, 2), "rotulo": f"{h:02d}h"}
            for h in range(HORA_INICIO, HORA_FIM)
        ],
        "almoco": {
            "esq": round((ALMOCO[0] - HORA_INICIO) * 60 / total * 100, 2),
            "larg": round((ALMOCO[1] - ALMOCO[0]) * 60 / total * 100, 2),
        },
    }


def montar_agenda(linhas):
    """Agrupa as consultas por medico e calcula a posicao (esq) e largura (larg) de cada bloco."""
    total = (HORA_FIM - HORA_INICIO) * 60
    larg = DURACAO_MIN / total * 100
    grupos = {}
    for linha in linhas:
        d = dict(linha)
        horas, minutos = map(int, d["hora"].split(":"))
        esq = (horas * 60 + minutos - HORA_INICIO * 60) / total * 100
        d["esq"] = round(min(max(esq, 0), 100 - larg), 2)
        d["larg"] = round(larg, 2)
        grupo = grupos.setdefault(d["id_medico"], {
            "id_medico": d["id_medico"], "medico": d["medico"],
            "especialidade": d["especialidade"], "consultas": []})
        grupo["consultas"].append(d)
    return sorted(grupos.values(), key=lambda g: g["medico"])


@app.route("/")
def index():
    dia = dia_da_agenda(request.args.get("data", "").strip())
    linhas = consultar(
        """
        SELECT * FROM v_consulta
        WHERE data = :dia
        ORDER BY data_hora_iso, medico
        """,
        {"dia": dia.strftime("%d/%m/%Y")},
    )
    colunas = {
        tabela: [c["name"] for c in consultar(f"PRAGMA table_info({tabela})")]
        for _, _, _, tabela in TABELAS
    }
    return render_template(
        "index.html", dia=dia,
        anterior=dia - timedelta(days=1), proximo=dia + timedelta(days=1),
        eixo=eixo_do_dia(), agenda=montar_agenda(linhas), consultas=linhas,
        contagem=Counter(l["status"] for l in linhas), status=STATUS, colunas=colunas)


# ---------------------------------------------------------------------------
# Especialidades
# ---------------------------------------------------------------------------
@app.route("/especialidades")
def listar_especialidades():
    especialidades = consultar(
        """
        SELECT e.id_especialidade, e.nome,
               (SELECT COUNT(*) FROM medicos m
                 WHERE m.id_especialidade = e.id_especialidade) AS medicos,
               (SELECT COUNT(*) FROM consultas c JOIN medicos m ON m.id_medico = c.id_medico
                 WHERE m.id_especialidade = e.id_especialidade) AS consultas
        FROM especialidades e
        ORDER BY e.nome
        """
    )
    return render_template("especialidades.html", especialidades=especialidades)


# ---------------------------------------------------------------------------
# Medicos
# ---------------------------------------------------------------------------
@app.route("/medicos")
def listar_medicos():
    filtro = {
        "especialidade": request.args.get("especialidade", default=0, type=int),
        "q": request.args.get("q", "").strip(),
    }
    medicos = consultar(
        """
        SELECT m.id_medico, m.nome, m.crm, m.id_especialidade, e.nome AS especialidade,
               (SELECT COUNT(*) FROM consultas c WHERE c.id_medico = m.id_medico) AS consultas
        FROM medicos m
        JOIN especialidades e ON e.id_especialidade = m.id_especialidade
        WHERE (:especialidade = 0 OR m.id_especialidade = :especialidade)
          AND (:q = '' OR m.nome LIKE '%' || :q || '%' OR m.crm LIKE '%' || :q || '%')
        ORDER BY m.nome
        """,
        filtro,
    )
    especialidades = consultar("SELECT id_especialidade, nome FROM especialidades ORDER BY nome")
    return render_template("medicos.html", medicos=medicos, especialidades=especialidades,
                           filtro=filtro, total=contar("medicos"))


@app.route("/medico/<int:id_medico>")
def detalhe_medico(id_medico):
    medico = consultar(
        """
        SELECT m.*, e.nome AS especialidade
        FROM medicos m JOIN especialidades e ON e.id_especialidade = m.id_especialidade
        WHERE m.id_medico = ?
        """,
        (id_medico,), um=True)
    if medico is None:
        nao_encontrado(f"O médico {id_medico} não existe.")
    consultas = consultar("SELECT * FROM v_consulta WHERE id_medico = ? ORDER BY data_hora_iso DESC",
                          (id_medico,))
    return render_template("medico_detalhe.html", medico=medico, consultas=consultas)


# ---------------------------------------------------------------------------
# Pacientes
# ---------------------------------------------------------------------------
@app.route("/pacientes")
def listar_pacientes():
    filtro = {"q": request.args.get("q", "").strip()}
    pacientes = consultar(
        """
        SELECT p.id_paciente, p.nome, p.data_nascimento, p.telefone, p.email,
               (SELECT COUNT(*) FROM consultas c WHERE c.id_paciente = p.id_paciente) AS consultas
        FROM pacientes p
        WHERE (:q = '' OR p.nome LIKE '%' || :q || '%' OR p.email LIKE '%' || :q || '%')
        ORDER BY p.nome
        """,
        filtro,
    )
    return render_template("pacientes.html", pacientes=pacientes, filtro=filtro,
                           total=contar("pacientes"))


@app.route("/paciente/<int:id_paciente>")
def detalhe_paciente(id_paciente):
    paciente = consultar("SELECT * FROM pacientes WHERE id_paciente = ?", (id_paciente,), um=True)
    if paciente is None:
        nao_encontrado(f"O paciente {id_paciente} não existe.")
    consultas = consultar("SELECT * FROM v_consulta WHERE id_paciente = ? ORDER BY data_hora_iso DESC",
                          (id_paciente,))
    return render_template("paciente_detalhe.html", paciente=paciente, consultas=consultas)


# ---------------------------------------------------------------------------
# Consultas
# ---------------------------------------------------------------------------
@app.route("/consultas")
def listar_consultas():
    filtro = {
        "status": request.args.get("status", "").strip(),
        "medico": request.args.get("medico", default=0, type=int),
        "dia": data_valida(request.args.get("dia", "").strip()),
    }
    # o campo de data do HTML envia AAAA-MM-DD; o banco guarda DD/MM/AAAA
    dia_br = date.fromisoformat(filtro["dia"]).strftime("%d/%m/%Y") if filtro["dia"] else ""
    consultas = consultar(
        """
        SELECT * FROM v_consulta
        WHERE (:status = '' OR status = :status)
          AND (:medico = 0 OR id_medico = :medico)
          AND (:dia_br = '' OR data = :dia_br)
        ORDER BY data_hora_iso, medico
        """,
        {**filtro, "dia_br": dia_br},
    )
    medicos = consultar("SELECT id_medico, nome FROM medicos ORDER BY nome")
    return render_template("consultas.html", consultas=consultas, medicos=medicos,
                           status=STATUS, filtro=filtro, total=contar("consultas"))


@app.route("/consulta/<int:id_consulta>")
def detalhe_consulta(id_consulta):
    consulta = consultar("SELECT * FROM v_consulta WHERE id_consulta = ?", (id_consulta,), um=True)
    if consulta is None:
        nao_encontrado(f"A consulta {id_consulta} não existe.")
    paciente = consultar("SELECT * FROM pacientes WHERE id_paciente = ?",
                         (consulta["id_paciente"],), um=True)
    medico = consultar("SELECT * FROM medicos WHERE id_medico = ?",
                       (consulta["id_medico"],), um=True)
    return render_template("consulta_detalhe.html", c=consulta, paciente=paciente, medico=medico)


# ---------------------------------------------------------------------------
# Execucao local (em hospedagem, o servidor WSGI importa 'app' diretamente)
# ---------------------------------------------------------------------------
def porta_livre(host, porta):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex((host, porta)) != 0


def escolher_porta(host="127.0.0.1", porta_inicial=5000):
    porta = porta_inicial
    while not porta_livre(host, porta):
        porta += 1
    return porta


if __name__ == "__main__":
    if not os.path.exists(DB_PATH):
        raise SystemExit("Banco clinica.db não encontrado. Rode antes: python gerar_csv.py e python criar_banco.py")
    porta = escolher_porta()
    print(f"Servidor em http://127.0.0.1:{porta}")
    app.run(debug=True, port=porta, use_reloader=False)
