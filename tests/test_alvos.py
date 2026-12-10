import os
import subprocess
from pathlib import Path
import pytest
from maw_agent import alvos

def sh(*a, cwd):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

def commit(repo: Path, arquivo: str, texto: str, msg: str) -> str:
    (repo / arquivo).parent.mkdir(parents=True, exist_ok=True)
    (repo / arquivo).write_text(texto)
    sh("add", "-A", cwd=repo); sh("commit", "-qm", msg, cwd=repo)
    return sh("rev-parse", "HEAD", cwd=repo)

@pytest.fixture
def mundo(tmp_path):
    origem = tmp_path / "origem"; origem.mkdir()
    sh("init", "-q", "-b", "main", cwd=origem)
    sh("config", "user.email", "t@t", cwd=origem); sh("config", "user.name", "t", cwd=origem)
    commit(origem, "Source/a.cpp", "1", "c1")
    sh("checkout", "-qb", "feature/x", cwd=origem); commit(origem, "Source/a.cpp", "2", "x")
    sh("checkout", "-q", "main", cwd=origem)
    sh("checkout", "-qb", "docs/y", cwd=origem); commit(origem, "README.md", "doc", "y")
    sh("checkout", "-q", "main", cwd=origem)
    sh("checkout", "-qb", "feature/mesclada", cwd=origem); commit(origem, "Source/b.cpp", "b", "m")
    sh("checkout", "-q", "main", cwd=origem); sh("merge", "-q", "--no-ff", "-m", "merge", "feature/mesclada", cwd=origem)
    bare = tmp_path / "github.git"
    sh("clone", "-q", "--bare", str(origem), str(bare), cwd=tmp_path)
    return {"tmp": tmp_path, "origem": origem, "bare": bare}

def test_espelho_sem_push(mundo):
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))
    assert sh("remote", "get-url", "--push", "origin", cwd=esp) == "nao-faca-push"

def test_descobre_main_e_branches_nao_mescladas(mundo):
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))
    lista, avisos = alvos.descobrir_alvos(esp, [])
    nomes = sorted(a.nome for a in lista)
    assert nomes == ["docs-y", "feature-x", "main"]

def test_mesma_arvore_de_codigo_compartilha(mundo):
    # docs/z sai do main atual e só muda o README: mesma árvore de código
    sh("checkout", "-qb", "docs/z", cwd=mundo["origem"]); commit(mundo["origem"], "README.md", "z", "z")
    sh("push", "-q", str(mundo["bare"]), "docs/z", cwd=mundo["origem"])
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))
    lista, _ = alvos.descobrir_alvos(esp, [])
    por_nome = {a.nome: a for a in lista}
    assert por_nome["main"].compartilha_com is None
    assert por_nome["docs-z"].compartilha_com == "main"
    # docs/y saiu do main ANTES do merge: árvore diferente, não compartilha
    assert por_nome["docs-y"].compartilha_com is None

def _clone_do_usuario(mundo, nome, branch):
    pasta = mundo["tmp"] / nome
    sh("clone", "-q", "-b", branch, str(mundo["bare"]), str(pasta), cwd=mundo["tmp"])
    sh("config", "user.email", "t@t", cwd=pasta); sh("config", "user.name", "t", cwd=pasta)
    return pasta

def test_clone_local_a_frente_vence(mundo):
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))
    pasta = _clone_do_usuario(mundo, "MAW_a1", "feature/x")
    novo = commit(pasta, "Source/a.cpp", "3", "local")
    locais = alvos.importar_clones_locais(esp, [pasta])
    lista, _ = alvos.descobrir_alvos(esp, locais)
    x = [a for a in lista if a.branch == "feature/x"]
    assert len(x) == 1 and x[0].commit == novo and x[0].origem == "local:MAW_a1"

def test_clone_local_igual_nao_duplica(mundo):
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))
    pasta = _clone_do_usuario(mundo, "MAW_a1", "feature/x")
    lista, _ = alvos.descobrir_alvos(esp, alvos.importar_clones_locais(esp, [pasta]))
    assert len([a for a in lista if a.branch == "feature/x"]) == 1

def test_clone_local_divergente_entra_os_dois(mundo):
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))
    pasta = _clone_do_usuario(mundo, "MAW_a1", "feature/x")
    commit(pasta, "Source/a.cpp", "local", "local")
    # GitHub anda por outro caminho
    sh("checkout", "-q", "feature/x", cwd=mundo["origem"]); commit(mundo["origem"], "Source/c.cpp", "gh", "gh")
    sh("push", "-q", str(mundo["bare"]), "feature/x", cwd=mundo["origem"])
    alvos.garantir_espelho(esp, str(mundo["bare"]))
    lista, _ = alvos.descobrir_alvos(esp, alvos.importar_clones_locais(esp, [pasta]))
    assert len([a for a in lista if a.branch == "feature/x"]) == 2

def test_clone_so_local_entra(mundo):
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))
    pasta = _clone_do_usuario(mundo, "MAW_a6", "main")
    sh("checkout", "-qb", "feature/so-local", cwd=pasta); c = commit(pasta, "Source/z.cpp", "z", "z")
    lista, _ = alvos.descobrir_alvos(esp, alvos.importar_clones_locais(esp, [pasta]))
    assert any(a.branch == "feature/so-local" and a.commit == c for a in lista)

def test_clone_sujo_gera_aviso(mundo):
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))
    pasta = _clone_do_usuario(mundo, "MAW_a1", "feature/x")
    (pasta / "Source" / "a.cpp").write_text("sujo")
    _, avisos = alvos.descobrir_alvos(esp, alvos.importar_clones_locais(esp, [pasta]))
    assert any("MAW_a1" in a and "não commitadas" in a for a in avisos)

def test_prova_intocada_detecta_mudanca_e_nao_escreve(mundo):
    pasta = _clone_do_usuario(mundo, "MAW", "main")
    idx = (pasta / ".git" / "index").stat().st_mtime_ns
    antes = alvos.prova_intocada([pasta])
    assert (pasta / ".git" / "index").stat().st_mtime_ns == idx
    assert alvos.comparar_provas(antes, alvos.prova_intocada([pasta])) == []
    (pasta / "Source" / "a.cpp").write_text("mexi")
    difs = alvos.comparar_provas(antes, alvos.prova_intocada([pasta]))
    assert difs and "MAW" in difs[0]

def test_worktree_no_commit_do_alvo(mundo, tmp_path):
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))
    lista, _ = alvos.descobrir_alvos(esp, [])
    x = next(a for a in lista if a.nome == "feature-x")
    wt = alvos.criar_worktree(esp, x, tmp_path / "alvos")
    assert (wt / "Source" / "a.cpp").read_text() == "2"
    assert alvos.criar_worktree(esp, x, tmp_path / "alvos") == wt  # reaproveita

def test_worktree_reaproveitada_troca_de_commit_limpa_sobras(mundo, tmp_path):
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))
    lista, _ = alvos.descobrir_alvos(esp, [])
    x = next(a for a in lista if a.nome == "feature-x")
    raiz = tmp_path / "alvos"
    wt = alvos.criar_worktree(esp, x, raiz)

    # feature/x anda no "GitHub": novo commit acrescenta .gitignore com build/
    sh("checkout", "-q", "feature/x", cwd=mundo["origem"])
    (mundo["origem"] / ".gitignore").write_text("build/\n")
    sh("add", "-A", cwd=mundo["origem"]); sh("commit", "-qm", "gitignore", cwd=mundo["origem"])
    novo_commit = sh("rev-parse", "HEAD", cwd=mundo["origem"])
    sh("push", "-q", str(mundo["bare"]), "feature/x", cwd=mundo["origem"])
    alvos.garantir_espelho(esp, str(mundo["bare"]))

    lista2, _ = alvos.descobrir_alvos(esp, [])
    x2 = next(a for a in lista2 if a.nome == "feature-x")
    assert x2.commit == novo_commit

    # sobras no worktree existente: um arquivo não rastreado e um "build" ignorado
    (wt / "lixo.txt").write_text("lixo")
    (wt / "build").mkdir(exist_ok=True)
    (wt / "build" / "obj.o").write_text("obj")

    wt2 = alvos.criar_worktree(esp, x2, raiz)

    assert wt2 == wt
    assert sh("rev-parse", "HEAD", cwd=wt2) == novo_commit
    assert (wt2 / "Source" / "a.cpp").read_text() == "2"
    assert (wt2 / ".gitignore").exists()
    assert not (wt2 / "lixo.txt").exists()
    assert (wt2 / "build" / "obj.o").exists()


# ---------- git sem prompt e com timeout ----------

def test_git_sem_prompt_e_com_timeout(monkeypatch, tmp_path):
    vistos = []

    def run_falso(args, **kw):
        vistos.append((args, kw))
        return subprocess.CompletedProcess(args, 0, "ok", "")

    monkeypatch.setattr(alvos.subprocess, "run", run_falso)
    alvos.git(["fetch", "-q", "origin"], tmp_path)
    alvos.git(["rev-parse", "HEAD"], tmp_path, leitura=True)
    (fetch_args, fetch_kw), (rp_args, rp_kw) = vistos
    for kw in (fetch_kw, rp_kw):
        assert kw["env"]["GIT_TERMINAL_PROMPT"] == "0" and kw["env"]["GCM_INTERACTIVE"] == "Never"
    assert fetch_kw["timeout"] == 600 and rp_kw["timeout"] == 60


def test_git_timeout_vira_runtimeerror_claro(monkeypatch, tmp_path):
    def run_lento(args, **kw):
        raise subprocess.TimeoutExpired(args, kw["timeout"])

    monkeypatch.setattr(alvos.subprocess, "run", run_lento)
    with pytest.raises(RuntimeError, match="não respondeu em 60 s"):
        alvos.git(["status"], tmp_path)


def test_clone_do_espelho_sem_prompt_e_com_timeout(monkeypatch, tmp_path):
    vistos = []

    def run_falso(args, **kw):
        vistos.append((args, kw))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(alvos.subprocess, "run", run_falso)
    alvos.garantir_espelho(tmp_path / "espelho", "https://exemplo.invalido/repo.git", buscar=False)
    clone_args, clone_kw = vistos[0]
    assert clone_args[:2] == ["git", "clone"] and clone_kw["timeout"] == 600
    assert clone_kw["env"]["GIT_TERMINAL_PROMPT"] == "0"


# ---------- worktree protegido ----------

def test_worktree_existente_numa_pasta_protegida_e_recusado(mundo, _sem_pastas_reais, monkeypatch):
    from maw_agent import sandbox
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))
    lista, _ = alvos.descobrir_alvos(esp, [])
    x = next(a for a in lista if a.nome == "feature-x")
    destino = _sem_pastas_reais / x.nome
    (destino / ".git").mkdir(parents=True)
    chamadas = []
    monkeypatch.setattr(alvos, "git", lambda *a, **k: chamadas.append(a) or "outro-commit")
    with pytest.raises(sandbox.EscritaProibida):
        alvos.criar_worktree(esp, x, _sem_pastas_reais)
    assert not any(args[0][0] in ("checkout", "clean") for args in chamadas)


# ---------- dois clones da mesma branch ----------

def test_dois_clones_divergentes_da_mesma_branch_nao_colidem(mundo):
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))
    a1 = _clone_do_usuario(mundo, "MAW_a1", "feature/x"); commit(a1, "Source/a.cpp", "a1", "a1")
    a2 = _clone_do_usuario(mundo, "MAW_A2", "feature/x"); commit(a2, "Source/a.cpp", "a2", "a2")
    sh("checkout", "-q", "feature/x", cwd=mundo["origem"]); commit(mundo["origem"], "Source/c.cpp", "gh", "gh")
    sh("push", "-q", str(mundo["bare"]), "feature/x", cwd=mundo["origem"])
    alvos.garantir_espelho(esp, str(mundo["bare"]))
    lista, _ = alvos.descobrir_alvos(esp, alvos.importar_clones_locais(esp, [a1, a2]))
    nomes = sorted(a.nome for a in lista if a.branch == "feature/x")
    assert nomes == ["feature-x", "feature-x-local-maw_a1", "feature-x-local-maw_a2"]


# ---------- prova de intocada ----------

def test_prova_de_pasta_sem_git_por_lista_de_arquivos(tmp_path):
    pasta = tmp_path / "MAW_sem_git"
    (pasta / "sub").mkdir(parents=True)
    (pasta / "sub" / "a.txt").write_text("1")
    antes = alvos.prova_intocada([pasta])
    assert antes["MAW_sem_git"]["tipo"] == "arquivos"
    assert antes["MAW_sem_git"]["arquivos"][0][:2] == ["sub/a.txt", 1]
    assert alvos.comparar_provas(antes, alvos.prova_intocada([pasta])) == []
    (pasta / "sub" / "b.txt").write_text("novo")
    difs = alvos.comparar_provas(antes, alvos.prova_intocada([pasta]))
    assert difs and "MAW_sem_git" in difs[0] and "sub/b.txt" in difs[0]


def test_prova_vazia_nao_e_verificada():
    assert alvos.comparar_provas({}, {}) == ["nenhuma pasta da MAW encontrada para provar"]


# ---------- alvos removidos: a branch sumiu do origin ----------

def test_branches_de_refs_ignora_head_e_aceita_nome_curto():
    refs = ["refs/remotes/origin/HEAD", "refs/remotes/origin/main", "refs/remotes/origin/feature/mesclada",
            "origin/docs/y", "", "refs/remotes/outro/z"]
    assert alvos.branches_de_refs(refs) == ["main", "feature/mesclada", "docs/y"]


def test_alvos_removidos_com_refs_falsos():
    """Só o main é alvo; `feature/mesclada` ainda existe no origin (já mesclada: fora dos alvos) e não é
    removida; as outras sumiram. Clone local leva a branch no nome (`<slug>-local-<pasta>`)."""
    origin = ["main", "feature/mesclada", "Docs/Com Espaco"]
    nomes = ["main", "feature-mesclada", "feature-apagada", "chore-sumiu", "feature-mesclada-local-maw2",
             "sumiu-local-maw3", "docs-com-espaco"]
    assert alvos.alvos_removidos(nomes, ["main"], origin) == {"feature-apagada", "chore-sumiu", "sumiu-local-maw3"}
    # alvo desta sprint nunca é removido, nem se a branch não estiver no origin (ex.: só num clone local)
    assert alvos.alvos_removidos(["so-local"], ["so-local"], []) == set()


def test_branches_do_origin_le_o_espelho_depois_do_prune(mundo):
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))
    assert "docs/y" in alvos.branches_do_origin(esp)
    sh("branch", "-D", "docs/y", cwd=mundo["bare"])  # apagada no GitHub
    alvos.garantir_espelho(esp, str(mundo["bare"]))  # o preparar da sprint busca com --prune
    antes = sh("for-each-ref", cwd=esp)
    branches = alvos.branches_do_origin(esp)
    assert "docs/y" not in branches and {"main", "feature/x", "feature/mesclada"} <= set(branches)
    assert "HEAD" not in branches
    assert sh("for-each-ref", cwd=esp) == antes  # só leitura


def test_script_python_da_raiz_conta_como_codigo(mundo):
    """Todo script .py da raiz (ex.: o serviço de IA) entra na assinatura da árvore, sem nome fixo."""
    sh("checkout", "-qb", "feature/servico", cwd=mundo["origem"]); commit(mundo["origem"], "servico_x.py", "p", "s")
    sh("push", "-q", str(mundo["bare"]), "feature/servico", cwd=mundo["origem"])
    sh("checkout", "-q", "main", cwd=mundo["origem"])
    sh("checkout", "-qb", "docs/w", cwd=mundo["origem"]); commit(mundo["origem"], "LEIAME.md", "w", "w")
    sh("push", "-q", str(mundo["bare"]), "docs/w", cwd=mundo["origem"])
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))
    por_nome = {a.nome: a for a in alvos.descobrir_alvos(esp, [])[0]}
    assert por_nome["feature-servico"].compartilha_com is None
    assert por_nome["docs-w"].compartilha_com == "main"


# ---------- branch que o main já tem inteira (cherry-pick) não é alvo ----------

def _commit_utf8(repo: Path, arquivo: str, texto: str, msg: str, data_autor: str | None = None) -> str:
    """Commit com o arquivo em UTF-8 e, se pedido, a data de autoria de outro commit (como no cherry-pick)."""
    (repo / arquivo).parent.mkdir(parents=True, exist_ok=True)
    (repo / arquivo).write_bytes(texto.encode("utf-8"))
    sh("add", "-A", cwd=repo)
    env = {**os.environ, **({"GIT_AUTHOR_DATE": data_autor} if data_autor else {})}
    subprocess.run(["git", "commit", "-qm", msg], cwd=repo, check=True, capture_output=True, env=env)
    return sh("rev-parse", "HEAD", cwd=repo)


def _na_branch(mundo, branch: str, *commits: tuple[str, str, str]) -> list[str]:
    """Cria `branch` a partir do main da origem com os commits (arquivo, texto, mensagem)."""
    o = mundo["origem"]
    sh("checkout", "-q", "main", cwd=o)
    sh("checkout", "-qb", branch, cwd=o)
    shas = [_commit_utf8(o, *c) for c in commits]
    sh("checkout", "-q", "main", cwd=o)
    return shas


def _publicar(mundo, *refs: str):
    sh("push", "-q", str(mundo["bare"]), *refs, cwd=mundo["origem"])
    return alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))


def _nomes_e_avisos(esp, locais=()):
    lista, avisos = alvos.descobrir_alvos(esp, list(locais))
    return sorted(a.nome for a in lista), avisos


def test_branch_com_todos_os_commits_levados_por_cherry_pick_nao_e_alvo(mundo):
    a, b = _na_branch(mundo, "feature/levada", ("Source/l.cpp", "l\n", "feat: l"), ("Source/m.cpp", "m\n", "feat: m"))
    sh("cherry-pick", "-x", a, b, cwd=mundo["origem"])
    esp = _publicar(mundo, "main", "feature/levada")
    assert alvos.commits_fora_do_main(esp, b) == (2, [])
    nomes, avisos = _nomes_e_avisos(esp)
    assert "feature-levada" not in nomes and {"main", "feature-x", "docs-y"} <= set(nomes)
    assert any(x.startswith("origin/feature/levada:") and "2 commit(s) já estão no origin/main" in x
               and "não é alvo" in x for x in avisos)


def test_cherry_pick_com_conflito_resolvido_conta_como_no_main(mundo):
    """O patch mudou no main (conflito resolvido), mas o cherry-pick conserva autor, data de autoria e título."""
    [k] = _na_branch(mundo, "feature/conflito", ("Source/k.cpp", "versao da branch\n", "fix: k"))
    data = sh("log", "-1", "--format=%aI", k, cwd=mundo["origem"])
    _commit_utf8(mundo["origem"], "Source/k.cpp", "versao resolvida no main\n", "fix: k", data_autor=data)
    esp = _publicar(mundo, "main", "feature/conflito")
    assert sh("cherry", "origin/main", k, cwd=esp).startswith("+")  # o patch-id sozinho não acharia
    assert alvos.commits_fora_do_main(esp, k) == (1, [])
    assert "feature-conflito" not in _nomes_e_avisos(esp)[0]


def test_mesmo_titulo_e_data_em_outro_arquivo_continua_alvo(mundo):
    [k] = _na_branch(mundo, "feature/parecida", ("Source/k.cpp", "k\n", "fix: k"))
    data = sh("log", "-1", "--format=%aI", k, cwd=mundo["origem"])
    _commit_utf8(mundo["origem"], "Source/outro.cpp", "outro\n", "fix: k", data_autor=data)
    esp = _publicar(mundo, "main", "feature/parecida")
    assert alvos.commits_fora_do_main(esp, k) == (1, [k])
    assert "feature-parecida" in _nomes_e_avisos(esp)[0]


def test_patch_refeito_so_com_acentos_e_espacos_conta_como_no_main(mundo):
    [t] = _na_branch(mundo, "feature/refeita",
                     ("Source/t.cpp", "// nao usa o cache\nint x = 1;\n", "test: aceita a ordem nova"))
    _commit_utf8(mundo["origem"], "Source/t.cpp", "// não usa o cache\nint  x = 1;\n\n", "test: aceita as duas ordens")
    esp = _publicar(mundo, "main", "feature/refeita")
    assert alvos.commits_fora_do_main(esp, t) == (1, [])
    assert "feature-refeita" not in _nomes_e_avisos(esp)[0]


def test_patch_com_outra_linha_continua_alvo(mundo):
    [t] = _na_branch(mundo, "feature/diferente", ("Source/t.cpp", "int x = 1;\n", "fix: t"))
    _commit_utf8(mundo["origem"], "Source/t.cpp", "int x = 2;\n", "fix: t de outro jeito")
    esp = _publicar(mundo, "main", "feature/diferente")
    assert alvos.commits_fora_do_main(esp, t) == (1, [t])


def test_branch_com_um_commit_novo_alem_dos_levados_continua_alvo(mundo):
    a, novo = _na_branch(mundo, "feature/meio", ("Source/a2.cpp", "a2\n", "feat: a2"), ("Source/n.cpp", "n\n", "feat: n"))
    sh("cherry-pick", "-x", a, cwd=mundo["origem"])
    esp = _publicar(mundo, "main", "feature/meio")
    assert alvos.commits_fora_do_main(esp, novo) == (2, [novo])
    nomes, avisos = _nomes_e_avisos(esp)
    assert "feature-meio" in nomes and not any("feature/meio" in x for x in avisos)


def test_clone_local_com_tudo_no_main_nao_e_alvo(mundo):
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))
    pasta = _clone_do_usuario(mundo, "MAW_lote", "main")
    sh("checkout", "-qb", "fix/lote", cwd=pasta)
    c = _commit_utf8(pasta, "Source/z.cpp", "z\n", "fix: z")
    sh("fetch", "-q", str(pasta), "fix/lote", cwd=mundo["origem"])
    sh("cherry-pick", "-x", c, cwd=mundo["origem"])
    _publicar(mundo, "main")
    nomes, avisos = _nomes_e_avisos(esp, alvos.importar_clones_locais(esp, [pasta]))
    assert "fix-lote" not in nomes
    assert any(x.startswith("MAW_lote: fix/lote:") and "não é alvo" in x for x in avisos)


def test_comparacao_que_falha_mantem_o_alvo_com_aviso(mundo, monkeypatch):
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))

    def quebrado(*a, **k):
        raise RuntimeError("git cherry falhou")

    monkeypatch.setattr(alvos, "commits_fora_do_main", quebrado)
    nomes, avisos = _nomes_e_avisos(esp)
    assert {"feature-x", "docs-y"} <= set(nomes)
    assert any("não deu para comparar" in x and "segue como alvo" in x for x in avisos)


# ---------- quem não é mais alvo sai de work/alvos com o build dentro ----------

def test_limpar_worktrees_tira_quem_nao_e_mais_alvo_com_o_build(mundo, tmp_path):
    esp = alvos.garantir_espelho(mundo["tmp"] / "espelho", str(mundo["bare"]))
    lista, _ = alvos.descobrir_alvos(esp, [])
    raiz = tmp_path / "alvos"
    for a in lista:
        if a.compartilha_com is None:
            alvos.criar_worktree(esp, a, raiz)
    x = next(a for a in lista if a.nome == "feature-x")
    velha = alvos.criar_worktree(esp, alvos.Alvo("feature-velha", "feature/velha", x.ref, x.commit, "github", "s"), raiz)
    obj = velha / "Builds" / "VisualStudio2022" / "x64" / "Release" / "App" / "a.obj"
    obj.parent.mkdir(parents=True)
    obj.write_bytes(b"0" * 4096)  # o build que ocupa o disco (fora do git)
    (raiz / "sobra-sem-git").mkdir()
    (raiz / "sobra-sem-git" / "x.txt").write_text("x")  # worktree que caiu pela metade
    removidas, erros = alvos.limpar_worktrees(esp, [a.nome for a in lista], raiz)
    assert removidas == ["feature-velha", "sobra-sem-git"] and erros == []
    assert not velha.exists() and not (raiz / "sobra-sem-git").exists()
    assert all((raiz / a.nome / "Source").is_dir() for a in lista if a.compartilha_com is None)
    assert "feature-velha" not in sh("worktree", "list", cwd=esp)


def test_limpar_worktrees_sem_pasta_nao_faz_nada(tmp_path):
    assert alvos.limpar_worktrees(tmp_path / "espelho", ["main"], tmp_path / "nao-existe") == ([], [])


def test_branch_de_validacao_de_ci_nao_e_alvo(mundo):
    _na_branch(mundo, "validation/ci-x", ("Source/v.cpp", "v\n", "ci: valida"))
    esp = _publicar(mundo, "main", "validation/ci-x")
    nomes, avisos = _nomes_e_avisos(esp)
    assert "validation-ci-x" not in nomes and "main" in nomes
    assert any(x.startswith("origin/validation/ci-x:") and "não é alvo" in x for x in avisos)
