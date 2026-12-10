"""Espelho próprio da MAW, descoberta de alvos, worktrees e prova de intocada."""
from __future__ import annotations
import hashlib
import os
import re
import subprocess
import time
import unicodedata
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

from . import config, sandbox

# o que da raiz é código (a documentação fica de fora); todo script .py da raiz também conta
CAMINHOS_DE_CODIGO = ("Source", "Builds", "JuceLibraryCode", "MAW_APP.jucer",
                      "requirements.txt", "pretrained_models")


@dataclass(frozen=True)
class Alvo:
    nome: str
    branch: str
    ref: str
    commit: str
    origem: str
    assinatura: str
    compartilha_com: str | None = None

    def como_dict(self) -> dict:
        return asdict(self)


# git nunca pede credencial na madrugada: sem prompt no terminal nem janela do gerenciador de credenciais
_ENV_GIT = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never"}
_LENTOS = ("fetch", "clone")


def _rodar_git(cmd: list[str], cwd: Path | None, timeout: int | None = None) -> subprocess.CompletedProcess:
    """Roda git sem prompt e com limite de tempo (600 s para fetch/clone, 60 s para o resto)."""
    sub = next((c for c in cmd[1:] if not c.startswith("-")), "")
    timeout = timeout or (600 if sub in _LENTOS else 60)
    try:
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env={**os.environ, **_ENV_GIT}, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{' '.join(cmd[:4])} não respondeu em {timeout} s (em {cwd}); "
                           "rede ou credencial travada?") from None


def git(args: list[str], cwd: Path, leitura: bool = False) -> str:
    base = ["git", "--no-optional-locks"] if leitura else ["git"]
    p = _rodar_git(base + args, cwd)
    if p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} falhou em {cwd}: {p.stderr.strip()}")
    return p.stdout.strip()


def slug(branch: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", branch.lower()).strip("-")


def garantir_espelho(espelho: Path = config.ESPELHO, url: str = config.URL_MAW,
                     buscar: bool = True) -> Path:
    espelho = Path(espelho)
    if not (espelho / ".git").exists():
        sandbox.criar_pasta(espelho.parent)
        p = _rodar_git(["git", "clone", "-q", "--no-checkout", url, str(espelho)], None)
        if p.returncode != 0:
            raise RuntimeError(f"git clone falhou para {espelho}: {p.stderr.strip()}")
    git(["remote", "set-url", "--push", "origin", "nao-faca-push"], espelho)
    if buscar:
        git(["fetch", "-q", "--prune", "origin"], espelho)
    return espelho


def importar_clones_locais(espelho: Path, pastas: list[Path]) -> list[dict]:
    """Lê o HEAD de cada clone do usuário para dentro do espelho (só lê a origem)."""
    out = []
    for pasta in pastas:
        if not (Path(pasta) / ".git").exists():
            continue
        branch = git(["branch", "--show-current"], pasta, leitura=True)
        if not branch:
            continue
        commit = git(["rev-parse", "HEAD"], pasta, leitura=True)
        sujo = bool(git(["status", "--porcelain", "--untracked-files=no"], pasta, leitura=True))
        ref = f"refs/locais/{Path(pasta).name}/{branch}"
        git(["fetch", "-q", "--no-tags", str(pasta), f"+HEAD:{ref}"], espelho)
        out.append({"pasta": str(pasta), "branch": branch, "commit": commit, "ref": ref, "sujo": sujo})
    return out


def _e_ancestral(espelho: Path, a: str, b: str) -> bool:
    return _rodar_git(["git", "merge-base", "--is-ancestor", a, b], espelho).returncode == 0


def _caminhos_de_codigo(espelho: Path, commit: str) -> list[str]:
    try:
        raiz = git(["ls-tree", "--name-only", commit], espelho).splitlines()
    except RuntimeError:
        raiz = []
    return list(CAMINHOS_DE_CODIGO) + sorted(n for n in raiz if n.endswith(".py") and n not in CAMINHOS_DE_CODIGO)


def _assinatura(espelho: Path, commit: str) -> str:
    h = hashlib.sha256()
    for c in _caminhos_de_codigo(espelho, commit):
        try:
            h.update(f"{c}={git(['rev-parse', f'{commit}:{c}'], espelho)}\n".encode())
        except RuntimeError:
            h.update(f"{c}=ausente\n".encode())
    return h.hexdigest()[:16]


# ---------- branch que o main já tem inteira ----------

# separador dos campos do `git log` (NUL: o git() tira os espaços das pontas, e \x1c a \x1f contam como espaço)
_SEP = "\x00"


def _normalizar(linha: str) -> str:
    """Uma linha de diff comparável: sem acentos, sem espaços e sem diferença de maiúsculas."""
    sem_acento = "".join(c for c in unicodedata.normalize("NFKD", linha) if not unicodedata.combining(c))
    return "".join(sem_acento.split()).casefold()


def _linhas_alteradas(espelho: Path, commit: str) -> tuple | None:
    """As linhas que o commit muda, por arquivo, normalizadas e sem contexto. None quando não há o que
    comparar (patch binário ou só linhas em branco)."""
    saida = git(["show", "--format=", "--no-color", "--no-ext-diff", "--no-renames", "-U0", commit], espelho)
    linhas: list[tuple[str, str, str]] = []
    arquivo, cabecalho = "", False
    for l in saida.splitlines():
        if l.startswith("diff --git "):
            arquivo, cabecalho = l[len("diff --git "):], True
        elif l.startswith("@@"):
            cabecalho = False
        elif cabecalho:
            if l.startswith(("Binary files ", "GIT binary patch")):
                return None
        elif l[:1] in ("+", "-"):
            n = _normalizar(l[1:])
            if n:
                linhas.append((arquivo, l[0], n))
    return tuple(linhas) or None


def _metadados(espelho: Path, faixa: str) -> dict[str, tuple[str, str, str]]:
    """Autor (e-mail), data de autoria e título de cada commit (sem os de merge) da `faixa`."""
    out = {}
    formato = "%x00".join(("%H", "%ae", "%aI", "%s"))
    for l in git(["log", "--no-merges", f"--format={formato}", faixa], espelho).splitlines():
        partes = l.split(_SEP, 3)
        if len(partes) == 4:
            out[partes[0]] = (partes[1].casefold(), partes[2], partes[3].strip())
    return out


def _arquivos(espelho: Path, faixa: str) -> dict[str, frozenset[str]]:
    """Os arquivos que cada commit (sem os de merge) da `faixa` muda."""
    out: dict[str, set[str]] = {}
    atual = None
    for l in git(["log", "--no-merges", "--no-renames", "--format=%x00%H", "--name-only", faixa],
                 espelho).splitlines():
        if l.startswith("\x00"):
            atual = l[1:].strip()
            out[atual] = set()
        elif l.strip() and atual:
            out[atual].add(l.strip())
    return {k: frozenset(v) for k, v in out.items()}


def commits_fora_do_main(espelho: Path, commit: str, base: str = "origin/main") -> tuple[int, list[str]]:
    """Quantos commits (sem os de merge) a branch tem além da `base` e quais deles a `base` não tem. Um
    commit conta como já na base quando ela tem:
    - o mesmo patch (`git cherry`, pelo patch-id);
    - o mesmo commit levado por cherry-pick com conflito resolvido: mesmo autor, mesma data de autoria,
      mesmo título e os mesmos arquivos (o cherry-pick conserva os três primeiros);
    - um commit que muda os mesmos arquivos com as mesmas linhas, comparadas sem contexto, sem espaços,
      sem acentos e sem diferença de maiúsculas (o patch refeito à mão)."""
    cherry = [l.split() for l in git(["cherry", base, commit], espelho).splitlines() if l.strip()]
    fora = [c[1] for c in cherry if len(c) == 2 and c[0] == "+"]
    if not fora:
        return len(cherry), []
    do_main, da_branch = _metadados(espelho, f"{commit}..{base}"), _metadados(espelho, f"{base}..{commit}")
    arq_main, arq_branch = _arquivos(espelho, f"{commit}..{base}"), _arquivos(espelho, f"{base}..{commit}")
    identidades = {(do_main[h], arq_main.get(h)) for h in do_main}
    fora = [h for h in fora if (da_branch.get(h), arq_branch.get(h)) not in identidades]
    linhas_main: dict[str, tuple | None] = {}
    restantes = []
    for h in fora:
        minhas = _linhas_alteradas(espelho, h) if arq_branch.get(h) else None
        achou = False
        for m, arqs in arq_main.items():
            if minhas is None or arqs != arq_branch.get(h):
                continue
            if m not in linhas_main:
                linhas_main[m] = _linhas_alteradas(espelho, m)
            if linhas_main[m] == minhas:
                achou = True
                break
        if not achou:
            restantes.append(h)
    return len(cherry), restantes


def _ja_no_main(espelho: Path, commit: str, rotulo: str, avisos: list[str]) -> bool:
    """A branch só tem commits que o origin/main já tem: não é alvo, e o aviso diz por quê. Se a
    comparação falha, ela segue como alvo (com aviso)."""
    try:
        total, fora = commits_fora_do_main(espelho, commit)
    except RuntimeError as ex:
        avisos.append(f"{rotulo}: não deu para comparar os commits com o origin/main ({ex}); segue como alvo")
        return False
    if total and not fora:
        avisos.append(f"{rotulo}: os {total} commit(s) já estão no origin/main (cherry-pick ou patch "
                      "equivalente); não é alvo")
        return True
    return False


# branches de validacao de CI (rodam no GitHub sobre um main antigo): nao sao codigo para testar a noite
PREFIXOS_IGNORADOS = ("validation/",)


def descobrir_alvos(espelho: Path, locais: list[dict]) -> tuple[list[Alvo], list[str]]:
    """Alvos: o origin/main, cada branch do origin e o HEAD de cada clone local que ele ainda não tem.
    Branch ancestral do main (mesclada) ou com todos os commits já no main (cherry-pick) fica de fora."""
    avisos: list[str] = []
    main = git(["rev-parse", "origin/main"], espelho)
    candidatos: dict[str, list[dict]] = {"main": [{"branch": "main", "ref": "origin/main",
                                                   "commit": main, "origem": "github"}]}
    for ref in git(["for-each-ref", "--format=%(refname:short)", "refs/remotes/origin"], espelho).splitlines():
        branch = ref.removeprefix("origin/")
        if branch in ("HEAD", "main", "origin") or not ref.startswith("origin/"):
            continue
        if branch.startswith(PREFIXOS_IGNORADOS):
            avisos.append(f"{ref}: branch de validacao de CI; não é alvo")
            continue
        commit = git(["rev-parse", ref], espelho)
        if _e_ancestral(espelho, commit, main) or _ja_no_main(espelho, commit, ref, avisos):
            continue
        candidatos.setdefault(branch, []).append({"branch": branch, "ref": ref, "commit": commit,
                                                  "origem": "github"})
    for loc in locais:
        nome_pasta = Path(loc["pasta"]).name
        if loc["sujo"]:
            avisos.append(f"{nome_pasta}: há alterações não commitadas em {loc['branch']}; não foram testadas")
        if _e_ancestral(espelho, loc["commit"], main) or \
                _ja_no_main(espelho, loc["commit"], f"{nome_pasta}: {loc['branch']}", avisos):
            continue
        existentes = candidatos.setdefault(loc["branch"], [])
        novo = {"branch": loc["branch"], "ref": loc["ref"], "commit": loc["commit"],
                "origem": f"local:{nome_pasta}", "pasta": nome_pasta}
        substituido = False
        for i, ex in enumerate(existentes):
            if ex["commit"] == novo["commit"] or _e_ancestral(espelho, novo["commit"], ex["commit"]):
                substituido = True  # igual ou atrás: o existente já cobre
                break
            if _e_ancestral(espelho, ex["commit"], novo["commit"]):
                existentes[i] = novo  # local à frente: vence
                substituido = True
                break
        if not substituido:
            existentes.append(novo)  # divergente ou só local
    lista: list[Alvo] = []
    vistos: dict[str, str] = {}
    for branch in ["main"] + sorted(b for b in candidatos if b != "main"):
        grupo = candidatos[branch]
        for c in grupo:
            # dois clones locais da mesma branch não podem colidir: o nome leva a pasta
            nome = (slug(branch) if len(grupo) == 1 or c["origem"] == "github"
                    else f"{slug(branch)}-local-{slug(c['pasta'])}")
            assin = _assinatura(espelho, c["commit"])
            lista.append(Alvo(nome, branch, c["ref"], c["commit"], c["origem"], assin, vistos.get(assin)))
            vistos.setdefault(assin, nome)
    return lista, avisos


def branches_de_refs(refs: Iterable[str]) -> list[str]:
    """Nomes das branches do origin em linhas de `git for-each-ref` (`refs/remotes/origin/<b>` ou
    `origin/<b>`), sem o `HEAD`."""
    out = []
    for ref in refs:
        ref = ref.strip()
        for prefixo in ("refs/remotes/origin/", "origin/"):
            if ref.startswith(prefixo):
                branch = ref[len(prefixo):]
                if branch and branch != "HEAD":
                    out.append(branch)
                break
    return out


def branches_do_origin(espelho: Path) -> list[str]:
    """As branches que o origin tem no espelho do agente (só leitura; o `preparar` busca com --prune)."""
    return branches_de_refs(git(["for-each-ref", "--format=%(refname)", "refs/remotes/origin"],
                                Path(espelho), leitura=True).splitlines())


def alvos_removidos(nomes: Iterable[str], alvos_sprint: Iterable[str], branches_origin: Iterable[str]) -> set[str]:
    """Dos `nomes` de alvo (ex.: os dos achados do histórico), os que não estão nesta sprint e cuja branch
    não existe mais no origin. O nome de um alvo é o `slug` da branch — ou `<slug>-local-<pasta>` para
    um clone local (ver `descobrir_alvos`). Uma branch que ainda existe (ex.: já mesclada no main, por
    isso fora dos alvos) não conta como removida."""
    atuais = set(alvos_sprint)
    slugs = {slug(b) for b in branches_origin}

    def tem_branch(nome: str) -> bool:
        return nome in slugs or any(nome.startswith(f"{s}-local-") for s in slugs)

    return {n for n in set(nomes) if n not in atuais and not tem_branch(n)}


def criar_worktree(espelho: Path, alvo: Alvo, raiz: Path = config.ALVOS_DIR) -> Path:
    destino = Path(raiz) / alvo.nome
    if (destino / ".git").exists():
        if git(["rev-parse", "HEAD"], destino) == alvo.commit:
            return destino
        sandbox.garantir_escrita(destino)  # checkout e clean escrevem: só fora das pastas da MAW
        git(["checkout", "-q", "--detach", "--force", alvo.commit], destino)
        git(["clean", "-fdq"], destino)  # sem -x: mantém o que o .gitignore ignora (ex.: build/)
        return destino
    sandbox.criar_pasta(Path(raiz))
    git(["worktree", "prune"], espelho)
    git(["worktree", "add", "-q", "--force", "--detach", str(destino), alvo.commit], espelho)
    return destino


def remover_worktree(espelho: Path, destino: Path, tentativas: int = 5, espera: float = 1.0) -> None:
    """`git worktree remove --force` (leva junto o que o build deixou dentro); se o Windows ainda segura
    algum arquivo (pdb, exe recém-fechado), tenta de novo e, no fim, apaga a pasta pela sandbox e poda o
    registro."""
    destino = Path(destino)
    sandbox.garantir_escrita(destino)
    ultimo: Exception | None = None
    for i in range(tentativas):
        try:
            if destino.exists():
                try:
                    git(["worktree", "remove", "--force", str(destino)], Path(espelho))
                except RuntimeError:
                    pass  # não registrada ou arquivo preso: a sandbox tenta abaixo
            if destino.exists():
                sandbox.remover(destino)
            ultimo = None
            break
        except OSError as ex:
            ultimo = ex
            time.sleep(espera * (i + 1))
    git(["worktree", "prune"], Path(espelho))
    if ultimo is not None or destino.exists():
        raise OSError(f"não consegui remover a worktree {destino}: {ultimo}")


def limpar_worktrees(espelho: Path, manter: Iterable[str],
                     raiz: Path | None = None) -> tuple[list[str], list[str]]:
    """Remove de `raiz` (work/alvos) a worktree de quem não é mais alvo (branch mesclada, apagada ou já
    inteira no main), com o build dentro: o disco volta. Devolve (removidas, erros); um erro não para as
    outras."""
    raiz = Path(raiz) if raiz is not None else config.ALVOS_DIR
    if not raiz.is_dir():
        return [], []
    manter = set(manter)
    removidas, erros = [], []
    for pasta in sorted(p for p in raiz.iterdir() if p.is_dir() and p.name not in manter):
        try:
            remover_worktree(espelho, pasta)
            removidas.append(pasta.name)
        except (OSError, RuntimeError) as ex:
            erros.append(f"worktree {pasta.name} não removida: {ex}")
    return removidas, erros


def _lista_de_arquivos(pasta: Path) -> list[list]:
    """(caminho relativo, tamanho, mtime em ns) de cada arquivo: a prova de uma pasta sem git."""
    out = []
    for arq in sorted(pasta.rglob("*")):
        if arq.is_file():
            st = arq.stat()
            out.append([arq.relative_to(pasta).as_posix(), st.st_size, st.st_mtime_ns])
    return out


def prova_intocada(pastas: list[Path]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for pasta in pastas:
        pasta = Path(pasta)
        if not pasta.is_dir():
            continue
        if not (pasta / ".git").exists():
            out[pasta.name] = {"tipo": "arquivos", "arquivos": _lista_de_arquivos(pasta)}
            continue
        status = git(["status", "--porcelain=v1", "--untracked-files=all"], pasta, leitura=True)
        diff = subprocess.run(["git", "--no-optional-locks", "diff", "HEAD", "--binary"], cwd=pasta,
                              capture_output=True, env={**os.environ, **_ENV_GIT}, timeout=60).stdout
        out[pasta.name] = {
            "tipo": "git",
            "head": git(["rev-parse", "HEAD"], pasta, leitura=True),
            "branch": git(["branch", "--show-current"], pasta, leitura=True),
            "hash_status": hashlib.sha256(status.encode()).hexdigest(),
            "hash_diff": hashlib.sha256(diff).hexdigest(),
        }
    return out


def _diferenca_de_arquivos(a: list[list], d: list[list]) -> str:
    antes = {x[0]: tuple(x[1:]) for x in a}
    depois = {x[0]: tuple(x[1:]) for x in d}
    novos = sorted(set(depois) - set(antes))
    removidos = sorted(set(antes) - set(depois))
    alterados = sorted(k for k in set(antes) & set(depois) if antes[k] != depois[k])
    partes = []
    for rotulo, lista in (("novos", novos), ("alterados", alterados), ("removidos", removidos)):
        if lista:
            exemplos = ", ".join(lista[:5]) + (" …" if len(lista) > 5 else "")
            partes.append(f"{len(lista)} {rotulo}: {exemplos}")
    return "; ".join(partes)


def comparar_provas(antes: dict, depois: dict) -> list[str]:
    if not antes and not depois:
        return ["nenhuma pasta da MAW encontrada para provar"]
    difs = []
    for nome in sorted(set(antes) | set(depois)):
        a, d = antes.get(nome), depois.get(nome)
        if a == d:
            continue
        if a and d and a.get("tipo") == d.get("tipo") == "arquivos":
            difs.append(f"{nome}: arquivos mudaram ({_diferenca_de_arquivos(a['arquivos'], d['arquivos'])})")
        else:
            campos = sorted(k for k in set((a or {})) | set((d or {})) if (a or {}).get(k) != (d or {}).get(k))
            difs.append(f"{nome}: mudou ({', '.join(campos)})")
    return difs
