import sys
import threading
import time

import pytest
from pathlib import Path
from maw_agent import build, trava_appdata

LOG = """
a.cpp(10,5): warning C4100: 'x': parâmetro formal não referenciado [C:\\p\\App.vcxproj]
a.cpp(10,5): warning C4100: 'x': parâmetro formal não referenciado [C:\\p\\App.vcxproj]
b.cpp(3,1): aviso C4244: conversão de 'double' para 'float' [C:\\p\\App.vcxproj]
c.cpp(7,2): error C2065: 'y': identificador não declarado [C:\\p\\App.vcxproj]
LINK : fatal error LNK1104: não é possível abrir o arquivo 'App.exe'
"""

def test_extrai_avisos_e_erros_sem_repetir():
    avisos, erros = build.extrair_diagnosticos(LOG)
    assert len(avisos) == 2 and "C4100" in avisos[0] and "C4244" in avisos[1]
    assert len(erros) == 2 and "C2065" in erros[0] and "LNK1104" in erros[1]

def test_extrai_diagnosticos_sem_prefixo_de_no_e_sem_repetir_o_resumo():
    log = ("     1>c.cpp(7,2): error C2065: 'y': identificador não declarado [C:\\p\\App.vcxproj]\n"
           "Build FAILED.\n"
           "         c.cpp(7,2): error C2065: 'y': identificador não declarado [C:\\p\\App.vcxproj]\n")
    _, erros = build.extrair_diagnosticos(log)
    assert erros == ["c.cpp(7,2): error C2065: 'y': identificador não declarado"]

def test_caminho_do_exe(tmp_path):
    assert build.caminho_exe(tmp_path, "Release") == \
        tmp_path / "Builds" / "VisualStudio2022" / "x64" / "Release" / "App" / "MAW_APP.exe"

def test_localiza_msbuild():
    p = build.localizar_msbuild()
    assert p.name.lower() == "msbuild.exe" and p.exists()

def test_projeto_inexistente_nao_levanta(tmp_path):
    r = build.compilar("x", tmp_path, "Release", tmp_path / "logs")
    assert r.ok is False and r.erros and "não existe" in r.erros[0]


def _projeto(tmp_path):
    wt = tmp_path / "wt"
    proj_dir = wt / "Builds" / "VisualStudio2022"
    proj_dir.mkdir(parents=True)
    (proj_dir / "MAW_APP_App.vcxproj").write_text("<Project></Project>")
    return wt


def _msbuild_falso(tmp_path, log: str, console: str = "", codigo: int = 1, criar_exe: Path | None = None):
    """MSBuild de mentira: escreve `log` no arquivo pedido em /flp:logfile=..., imprime `console`
    e sai com `codigo`. Um .cmd repassa a linha de comando crua (%*) para um script Python."""
    script = tmp_path / "falso_msbuild.py"
    script.write_text(
        "import os, sys\n"
        f"LOG = {log!r}\nCONSOLE = {console!r}\nEXE = {str(criar_exe) if criar_exe else None!r}\n"
        "flp = next(a for a in sys.argv[1:] if a.lower().startswith('/flp:'))\n"
        "caminho = flp[len('/flp:logfile='):].split(';')[0]\n"
        "open(caminho, 'w', encoding='utf-8').write(LOG)\n"
        "print(CONSOLE)\n"
        "if EXE:\n"
        "    os.makedirs(os.path.dirname(EXE), exist_ok=True)\n"
        "    open(EXE, 'wb').write(b'MZ')\n"
        # exe 'antigo' (2000): como numa compilação incremental que não religa
        "    os.utime(EXE, (946684800, 946684800))\n"
        f"sys.exit({codigo})\n", encoding="utf-8")
    fake = tmp_path / "falso.cmd"
    fake.write_text(f'@"{sys.executable}" "{script}" %*\r\n@exit /b %errorlevel%\r\n')
    return fake


def test_msbuild_nonzero_sem_erro_reconhecivel(tmp_path):
    """Fallback: MSBuild sai nonzero mas sem diagnostic reconhecível."""
    wt = _projeto(tmp_path)
    fake_key = "AIza" + "Z" * 35
    fake = _msbuild_falso(tmp_path, f"algo deu errado\n{fake_key}\n")
    r = build.compilar("x", wt, "Release", tmp_path / "logs", msbuild=fake)
    assert r.ok is False
    assert r.erros and any("código 1" in e for e in r.erros)
    log_content = (tmp_path / "logs" / "build-x-Release.log").read_text(encoding="utf-8")
    assert "[REDACTED]" in log_content and fake_key not in log_content


def test_msbuild_sem_reuso_de_no_e_log_em_arquivo(tmp_path, monkeypatch):
    wt = _projeto(tmp_path)
    chamadas = []

    def run_falso(args, **kw):
        chamadas.append((args, kw))
        return build.subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(build.subprocess, "run", run_falso)
    build.compilar("x", wt, "Release", tmp_path / "logs", msbuild=tmp_path / "msbuild.exe")
    [(args, kw)] = chamadas
    assert "/nodeReuse:false" in args
    log = tmp_path / "logs" / "build-x-Release.log"
    assert f"/flp:logfile={log};encoding=UTF-8;verbosity=normal" in args
    # nada de pipe: nós do MSBuild herdariam a ponta e o processo nunca "terminaria"
    assert "capture_output" not in kw
    assert kw.get("stdout") not in (None, build.subprocess.PIPE)


def test_diagnosticos_vem_do_arquivo_de_log_redigidos(tmp_path):
    wt = _projeto(tmp_path)
    chave = "AIza" + "Q" * 35
    fake = _msbuild_falso(
        tmp_path,
        f"  1>c.cpp(7,2): error C2065: 'y' {chave}: identificador não declarado [C:\\p\\App.vcxproj]\n",
        console="d.cpp(1,1): error C9999: so no console")
    r = build.compilar("x", wt, "Release", tmp_path / "logs", msbuild=fake)
    assert r.erros == ["c.cpp(7,2): error C2065: 'y' [REDACTED]: identificador não declarado"]


def test_build_ok_marca_o_exe_como_desta_compilacao(tmp_path):
    wt = _projeto(tmp_path)
    exe = build.caminho_exe(wt, "Release")
    fake = _msbuild_falso(tmp_path, "Build succeeded.\n", codigo=0, criar_exe=exe)
    antes = time.time() - 1
    r = build.compilar("x", wt, "Release", tmp_path / "logs", msbuild=fake)
    assert r.ok and exe.stat().st_mtime >= antes


# ---------- memória: ferramentas de 64 bits, compiladores pela memória livre, retentativa ----------

HEAP = ("  1>C:\\w\\Source\\a.cpp(148): fatal error C1002: compiler is out of heap space in pass 2 "
        "[C:\\w\\App.vcxproj]\n")
HEAP_1060 = "c.cpp(9): fatal error C1060: compiler is out of heap space [C:\\w\\App.vcxproj]\n"
SUCESSO = "Build succeeded.\n"


class _MsbuildRoteiro:
    """subprocess.run falso para o MSBuild: cada chamada escreve no log o texto da vez (o último se
    repete), cria o exe quando o texto não tem erro e guarda os argumentos e se a trava estava na mão."""

    def __init__(self, wt, cfg, textos):
        self.exe = build.caminho_exe(wt, cfg)
        self.textos = list(textos)
        self.chamadas = []
        self.com_trava = []
        self.prazos = []

    def __call__(self, args, **kw):
        self.chamadas.append(args)
        self.prazos.append(kw.get("timeout"))
        self.com_trava.append(trava_appdata.trava(build.caminho_da_trava()).presa_por_mim())
        texto = self.textos[min(len(self.chamadas), len(self.textos)) - 1]
        log = next(a for a in args if a.startswith("/flp:"))[len("/flp:logfile="):].split(";")[0]
        Path(log).write_text(texto, encoding="utf-8")
        ok = "error" not in texto
        if ok:
            self.exe.parent.mkdir(parents=True, exist_ok=True)
            self.exe.write_bytes(b"MZ")
        return build.subprocess.CompletedProcess(args, 0 if ok else 1)

    def compiladores(self):
        return [int(next(a for a in c if a.startswith("/p:CL_MPCount=")).split("=")[1]) for c in self.chamadas]


def _com_roteiro(monkeypatch, wt, cfg, textos):
    roteiro = _MsbuildRoteiro(wt, cfg, textos)
    monkeypatch.setattr(build.subprocess, "run", roteiro)
    monkeypatch.setattr(build.os, "cpu_count", lambda: 16)
    return roteiro


def _compilar(tmp_path, wt, cfg="Release"):
    return build.compilar("x", wt, cfg, tmp_path / "logs", msbuild=tmp_path / "msbuild.exe")


def test_compiladores_cabem_na_memoria_livre():
    gb = build.GB
    assert build.compiladores_para(20 * gb, "Release", 16) == 8  # (20 - 4 de reserva) / 2
    assert build.compiladores_para(20 * gb, "Debug", 16) == 10  # (20 - 4) / 1,5
    assert build.compiladores_para(5 * gb, "Release", 16) == 1  # pouca memória: um só
    assert build.compiladores_para(1 * gb, "Debug", 16) == 1  # abaixo da reserva: ainda um
    assert build.compiladores_para(200 * gb, "Debug", 16) == 16  # nunca mais que os núcleos


def test_msbuild_com_ferramentas_de_64_bits_um_projeto_por_vez_e_compiladores_pela_memoria(tmp_path, monkeypatch):
    wt = _projeto(tmp_path)
    monkeypatch.setattr(build, "memoria_livre", lambda: 12 * build.GB)
    roteiro = _com_roteiro(monkeypatch, wt, "Release", [SUCESSO])
    r = _compilar(tmp_path, wt)
    [args] = roteiro.chamadas
    assert "/p:PreferredToolArchitecture=x64" in args and "/m:1" in args and "/m" not in args
    assert roteiro.compiladores() == [4]  # (12 - 4) / 2
    assert roteiro.com_trava == [True]  # o MSBuild roda com a trava das compilações na mão
    assert r.ok and r.compiladores == 4 and r.memoria_livre_gb == 12.0 and r.retentativa is None
    assert not trava_appdata.trava(build.caminho_da_trava()).presa_por_mim()  # e ela foi solta


def test_falta_de_heap_refaz_uma_vez_com_um_compilador_e_guarda_o_primeiro_log(tmp_path, monkeypatch):
    wt = _projeto(tmp_path)
    roteiro = _com_roteiro(monkeypatch, wt, "Release", [HEAP, SUCESSO])
    r = _compilar(tmp_path, wt)
    assert roteiro.compiladores() == [14, 1]  # 32 GB livres: (32 - 4) / 2; depois um só
    assert roteiro.prazos == [5400, 2 * 5400]  # com um compilador só o prazo dobra
    assert r.ok and r.compiladores == 1 and r.erros == []
    ret = r.retentativa
    assert "C1002" in ret["motivo"] and ret["compiladores_antes"] == 14 and ret["ok"] is True
    antes = tmp_path / "logs" / ret["log_antes"]
    assert antes.name == "build-x-Release-sem-memoria.log" and "C1002" in antes.read_text(encoding="utf-8")
    assert "C1002" not in (tmp_path / "logs" / "build-x-Release.log").read_text(encoding="utf-8")
    assert r.como_dict()["retentativa"] == ret  # vai para o JSON do build


def test_falta_de_heap_que_continua_falha_depois_da_unica_retentativa(tmp_path, monkeypatch):
    wt = _projeto(tmp_path)
    roteiro = _com_roteiro(monkeypatch, wt, "Debug", [HEAP_1060])
    r = _compilar(tmp_path, wt, "Debug")
    assert roteiro.compiladores() == [16, 1]  # Debug com 32 GB: (32 - 4) / 1,5 passa dos 16 núcleos
    assert not r.ok and "C1060" in r.erros[0]
    assert r.retentativa["ok"] is False and build.erro_sem_memoria(r.erros)


def test_erro_de_codigo_nao_refaz_o_build(tmp_path, monkeypatch):
    wt = _projeto(tmp_path)
    roteiro = _com_roteiro(monkeypatch, wt, "Release",
                           ["c.cpp(7,2): error C2065: 'y': identificador não declarado [C:\\p\\App.vcxproj]\n"])
    r = _compilar(tmp_path, wt)
    assert len(roteiro.chamadas) == 1 and not r.ok and r.retentativa is None
    assert not (tmp_path / "logs" / "build-x-Release-sem-memoria.log").exists()


def _espera_sem_dormir(monkeypatch):
    original = build.esperar_builds_alheios
    monkeypatch.setattr(build, "esperar_builds_alheios", lambda: original(dormir=lambda s: None))


def test_release_espera_os_builds_de_fora_terminarem(tmp_path, monkeypatch):
    wt = _projeto(tmp_path)
    fila = [["cl.exe (11)", "link.exe (12)"], ["link.exe (12)"], []]
    monkeypatch.setattr(build, "processos_de_build", lambda: fila.pop(0) if fila else [])
    _espera_sem_dormir(monkeypatch)
    roteiro = _com_roteiro(monkeypatch, wt, "Release", [SUCESSO])
    r = _compilar(tmp_path, wt)
    assert fila == [] and roteiro.compiladores() == [14]
    assert r.espera_builds_alheios["processos"] == ["cl.exe (11)", "link.exe (12)"]
    assert r.espera_builds_alheios["terminaram"] is True


def test_debug_nao_espera_os_builds_de_fora(tmp_path, monkeypatch):
    wt = _projeto(tmp_path)
    vistos = []
    monkeypatch.setattr(build, "processos_de_build", lambda: vistos.append(1) or ["cl.exe (11)"])
    roteiro = _com_roteiro(monkeypatch, wt, "Debug", [SUCESSO])
    r = _compilar(tmp_path, wt, "Debug")
    assert vistos == [] and r.espera_builds_alheios is None and len(roteiro.chamadas) == 1


def test_release_com_build_de_fora_que_nao_termina_vai_com_um_compilador(tmp_path, monkeypatch):
    wt = _projeto(tmp_path)
    monkeypatch.setattr(build, "processos_de_build", lambda: ["cl.exe (11)"])
    _espera_sem_dormir(monkeypatch)
    roteiro = _com_roteiro(monkeypatch, wt, "Release", [SUCESSO])
    r = _compilar(tmp_path, wt)
    assert roteiro.compiladores() == [1] and r.espera_builds_alheios["terminaram"] is False


def test_esperar_builds_alheios_sem_nenhum_nao_espera():
    dormiu = []
    assert build.esperar_builds_alheios(listar=lambda: [], dormir=dormiu.append) is None and dormiu == []


def test_esperar_builds_alheios_para_no_prazo():
    dormiu = []
    r = build.esperar_builds_alheios(espera=60, passo=15, listar=lambda: ["link.exe (7)"], dormir=dormiu.append)
    assert dormiu == [15, 15, 15, 15] and r["terminaram"] is False and r["processos"] == ["link.exe (7)"]


def test_uma_compilacao_do_agente_por_vez(tmp_path, monkeypatch):
    """Outra compilação do agente com a trava na mão: esta espera (aqui, prazo zero) e não chama o MSBuild."""
    wt = _projeto(tmp_path)
    roteiro = _com_roteiro(monkeypatch, wt, "Release", [SUCESSO])
    monkeypatch.setattr(build, "ESPERA_TRAVA", 0)
    posse = trava_appdata.adquirir(0, caminho=build.caminho_da_trava())
    caixa = {}

    def compila():
        try:
            _compilar(tmp_path, wt)
        except build.CompilacaoOcupada as ex:
            caixa["erro"] = str(ex)

    try:
        t = threading.Thread(target=compila)
        t.start()
        t.join(10)
        assert "outra compilação do agente" in caixa["erro"] and roteiro.chamadas == []
    finally:
        posse.liberar()
    assert _compilar(tmp_path, wt).ok and len(roteiro.chamadas) == 1


@pytest.mark.lento
def test_compila_main_de_verdade():
    from maw_agent import config
    wt = config.ALVOS_DIR / "main"
    r = build.compilar("main", wt, "Release", config.WORK / "logs-teste")
    assert r.ok and Path(r.exe).exists()
