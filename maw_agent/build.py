"""Compila um alvo com o MSBuild do VS 2022 Build Tools, sem estourar a memória da máquina.

- Ferramentas de 64 bits (`PreferredToolArchitecture=x64`): o vinculador de 32 bits esbarra nos 4 GB de
  endereço na geração de código do Release (/LTCG) e o build sai com C1002 mesmo com memória sobrando.
- Uma compilação do agente por vez (trava em arquivo, vale entre processos), e o Release ainda espera os
  `cl.exe`/`link.exe` de fora terminarem: ele nunca roda junto com outro build.
- Quantos compiladores rodam juntos (`CL_MPCount`, um projeto por vez com `/m:1`) sai da memória física
  livre na hora de começar.
- Falta de heap do compilador (C1002, C1060) refaz o build uma vez com um compilador só. O log da primeira
  tentativa fica, e a retentativa vai para o JSON do build.
"""
from __future__ import annotations
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

import psutil

from . import config as _config
from . import redacao, sandbox, trava_appdata

_RX_AVISO = re.compile(r"\b(?:warning|aviso)\s+([A-Z]{1,4}\d{3,5})\s*:", re.IGNORECASE)
_RX_ERRO = re.compile(r"\b(?:error|erro)\s+([A-Z]{1,4}\d{3,5})\s*:", re.IGNORECASE)
_RX_PREFIXO_NO = re.compile(r"^\s*\d+>")  # o "  1>" que o MSBuild põe nas linhas com /m
_RX_PROJETO_FINAL = re.compile(r"\s+\[[^\[\]]+\.(?:vcxproj|vcxitems|sln|proj|targets|props)\]\s*$",
                               re.IGNORECASE)  # o " [C:\...\App.vcxproj]" do fim da linha

GB = 1024 ** 3
RESERVA_GB = 4.0  # o que fica para o sistema e o resto da máquina
GB_POR_COMPILADOR = {"Release": 2.0, "Debug": 1.5}  # o Release otimiza com /GL e pesa mais por processo
ERROS_SEM_MEMORIA = ("C1002", "C1060")  # heap do compilador esgotado
_RX_SEM_MEMORIA = re.compile(r"\b(?:" + "|".join(ERROS_SEM_MEMORIA) + r")\b")
PROCESSOS_DE_BUILD = ("cl.exe", "link.exe")
ESPERA_BUILD_ALHEIO = 30 * 60  # depois disso o Release vai com um compilador só
PASSO_ESPERA = 15.0
ESPERA_TRAVA = 4 * 3600  # outra compilação do agente (uma manual junto com a da noite, por exemplo)
AVISO_TRAVA = "esperando outra compilação do agente terminar"
POUCOS_COMPILADORES = 4  # abaixo disso o build demora mais e o prazo dobra


class CompilacaoOcupada(RuntimeError):
    """A trava das compilações do agente não ficou livre no prazo: nada foi compilado."""


@dataclass
class ResultadoBuild:
    alvo: str
    config: str
    ok: bool
    segundos: float
    avisos: list[str]
    erros: list[str]
    exe: str | None
    log: str
    compiladores: int | None = None  # CL_MPCount da última tentativa
    memoria_livre_gb: float | None = None  # memória física livre quando o build começou
    espera_builds_alheios: dict | None = None  # o Release esperou cl.exe/link.exe de fora
    retentativa: dict | None = None  # refeito com um compilador só por falta de heap

    def como_dict(self) -> dict:
        return asdict(self)


def localizar_msbuild() -> Path:
    vswhere = Path(r"C:\Program Files (x86)\Microsoft Visual Studio\Installer\vswhere.exe")
    if vswhere.exists():
        p = subprocess.run([str(vswhere), "-latest", "-products", "*", "-requires",
                            "Microsoft.Component.MSBuild", "-find", r"MSBuild\**\Bin\MSBuild.exe"],
                           capture_output=True, text=True, timeout=60)
        for linha in p.stdout.splitlines():
            if linha.strip() and Path(linha.strip()).exists():
                return Path(linha.strip())
    raise FileNotFoundError("MSBuild não encontrado (VS 2022 Build Tools)")


def extrair_diagnosticos(texto: str) -> tuple[list[str], list[str]]:
    def coletar(rx: re.Pattern[str]) -> list[str]:
        vistos: dict[str, None] = {}
        for linha in texto.splitlines():
            if rx.search(linha):
                vistos.setdefault(_RX_PROJETO_FINAL.sub("", _RX_PREFIXO_NO.sub("", linha)).strip(), None)
        return list(vistos)
    return coletar(_RX_AVISO), coletar(_RX_ERRO)


def caminho_exe(worktree: Path, config: str) -> Path:
    return Path(worktree) / "Builds" / "VisualStudio2022" / "x64" / config / "App" / "MAW_APP.exe"


def _ler(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""


# ---------- memória e outros builds ----------

def caminho_da_trava() -> Path:
    """O arquivo da trava das compilações do agente (os testes trocam isto)."""
    return _config.WORK / "compilacao.lock"


def memoria_livre() -> int:
    """Memória física disponível agora, em bytes."""
    return int(psutil.virtual_memory().available)


def processos_de_build() -> list[str]:
    """Os `cl.exe` e `link.exe` rodando agora na máquina, como 'nome (pid)'."""
    out = []
    for p in psutil.process_iter(["name", "pid"]):
        nome = (p.info.get("name") or "").lower()
        if nome in PROCESSOS_DE_BUILD:
            out.append(f"{nome} ({p.info['pid']})")
    return sorted(out)


def compiladores_para(livre: int, config: str, nucleos: int | None = None) -> int:
    """Quantos compiladores cabem na memória livre: o que passa da reserva dividido pelo peso de cada
    um, entre 1 e o número de núcleos."""
    nucleos = nucleos or os.cpu_count() or 1
    por = GB_POR_COMPILADOR.get(config, max(GB_POR_COMPILADOR.values())) * GB
    return max(1, min(nucleos, int((livre - RESERVA_GB * GB) // por)))


def esperar_builds_alheios(espera: float = ESPERA_BUILD_ALHEIO, passo: float = PASSO_ESPERA,
                           listar: Callable[[], list[str]] | None = None,
                           dormir: Callable[[float], None] = time.sleep) -> dict | None:
    """Espera os cl.exe/link.exe de fora terminarem, até `espera` s. None quando não havia nenhum; senão
    {"processos": os que foram vistos, "segundos": quanto esperou, "terminaram": se acabaram no prazo}."""
    listar = listar or processos_de_build
    atuais = listar()
    if not atuais:
        return None
    vistos = set(atuais)
    inicio = time.monotonic()
    for _ in range(max(1, int(espera // passo))):
        dormir(passo)
        atuais = listar()
        vistos.update(atuais)
        if not atuais:
            break
    return {"processos": sorted(vistos), "segundos": round(time.monotonic() - inicio, 1),
            "terminaram": not atuais}


def erro_sem_memoria(erros: list[str]) -> str | None:
    """O primeiro erro de heap esgotado do compilador (C1002, C1060), se houver."""
    return next((e for e in erros if _RX_SEM_MEMORIA.search(e)), None)


# ---------- MSBuild ----------

def _rodar_msbuild(alvo: str, worktree: Path, config: str, projeto: Path, log: Path, msbuild: Path,
                   timeout: int, compiladores: int) -> ResultadoBuild:
    """Uma execução do MSBuild. O log vem do file logger (/flp) e a saída do console vai para um
    arquivo: com pipes, os nós do MSBuild herdariam a ponta e o processo "nunca terminaria".
    Os diagnósticos são extraídos do log já redigido. Com poucos compiladores o prazo dobra."""
    if compiladores < POUCOS_COMPILADORES:
        timeout *= 2
    sandbox.criar_pasta(log.parent)
    sandbox.garantir_escrita(log)
    console = sandbox.garantir_escrita(log.with_name(log.name + ".console.txt"))
    log.unlink(missing_ok=True)  # um log de uma execução anterior não pode passar por este
    inicio = time.monotonic()
    extra = ""
    with open(console, "w", encoding="utf-8") as saida_console:
        try:
            p = subprocess.run([str(msbuild), str(projeto), f"/p:Configuration={config}", "/p:Platform=x64",
                                "/p:PreferredToolArchitecture=x64", f"/p:CL_MPCount={compiladores}", "/m:1",
                                "/nologo", "/v:minimal", "/nodeReuse:false",
                                f"/flp:logfile={log};encoding=UTF-8;verbosity=normal"],
                               stdin=subprocess.DEVNULL, stdout=saida_console, stderr=subprocess.STDOUT,
                               timeout=timeout)
            codigo = p.returncode
        except subprocess.TimeoutExpired:
            codigo, extra = -1, f"\nTIMEOUT depois de {timeout}s"
    segundos = round(time.monotonic() - inicio, 1)
    texto_console = redacao.redigir(_ler(console))
    sandbox.remover(console)
    # sem log do file logger (ex.: o MSBuild recusou um argumento), o console é o que existe
    texto = redacao.redigir(_ler(log)) or texto_console
    sandbox.escrever_texto(log, texto + extra)
    avisos, erros = extrair_diagnosticos(texto)
    exe = caminho_exe(worktree, config)
    ok = codigo == 0 and exe.exists()
    if ok:
        # compilação incremental sem religar não toca o exe; o build desta sprint o confirmou,
        # então ele passa a contar como "desta compilação" (C2: suíte só roda sobre binário novo)
        sandbox.garantir_escrita(exe)
        os.utime(exe, None)
    if codigo != 0 and not erros:
        erros = [f"MSBuild saiu com código {codigo} sem erro reconhecível; ver {log.name}"]
    return ResultadoBuild(alvo, config, ok, segundos, avisos, erros, str(exe) if ok else None, str(log),
                          compiladores=compiladores)


def compilar(alvo: str, worktree: Path, config: str, pasta_logs: Path,
             msbuild: Path | None = None, timeout: int = 5400) -> ResultadoBuild:
    """Compila com a trava das compilações do agente na mão. O Release espera os builds de fora (e vai
    com um compilador só se eles não terminam no prazo); os compiladores saem da memória livre. Falta de
    heap refaz o build uma vez com um compilador só, guardando o log da primeira tentativa."""
    projeto = Path(worktree) / "Builds" / "VisualStudio2022" / "MAW_APP_App.vcxproj"
    log = Path(pasta_logs) / f"build-{alvo}-{config}.log"
    if not projeto.exists():
        return ResultadoBuild(alvo, config, False, 0.0, [], [f"projeto não existe: {projeto}"], None, str(log))
    msbuild = msbuild or localizar_msbuild()
    posse = trava_appdata.adquirir(ESPERA_TRAVA, caminho=caminho_da_trava(), aviso=AVISO_TRAVA)
    if posse is None:
        raise CompilacaoOcupada(f"outra compilação do agente segurou a trava por mais de {ESPERA_TRAVA} s: "
                                f"{alvo} {config} não foi compilado")
    with posse:
        espera = esperar_builds_alheios() if config == "Release" else None
        livre = memoria_livre()
        n = 1 if espera and not espera["terminaram"] else compiladores_para(livre, config)
        r = _rodar_msbuild(alvo, worktree, config, projeto, log, msbuild, timeout, n)
        motivo = None if r.ok else erro_sem_memoria(r.erros)
        if motivo:
            log_antes = log.with_name(f"{log.stem}-sem-memoria{log.suffix}")
            if log.is_file():
                sandbox.copiar(log, log_antes)
            livre_antes = livre
            livre = memoria_livre()
            r2 = _rodar_msbuild(alvo, worktree, config, projeto, log, msbuild, timeout, 1)
            r2.retentativa = {"motivo": motivo, "compiladores_antes": n, "segundos_antes": r.segundos,
                              "log_antes": log_antes.name if log_antes.is_file() else None,
                              "memoria_livre_gb": round(livre / GB, 1), "ok": r2.ok}
            r2.segundos = round(r.segundos + r2.segundos, 1)
            livre, r = livre_antes, r2
        r.memoria_livre_gb = round(livre / GB, 1)
        r.espera_builds_alheios = espera
    return r
