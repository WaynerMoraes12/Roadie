"""Tests para a captura de OutputDebugString (protocolo DBWIN) usada para pegar jassert."""
import ctypes, os, time
from maw_agent import saude


def test_captura_outputdebugstring_do_proprio_processo():
    with saude.CapturaDepuracao() as cap:
        time.sleep(0.2)
        ctypes.windll.kernel32.OutputDebugStringW("JUCE Assertion failure in x.cpp:10")
        time.sleep(0.5)
    assert cap.erro is None
    textos = saude.filtrar(cap.mensagens, os.getpid())
    assert saude.assercoes(textos) == ["JUCE Assertion failure in x.cpp:10"]


def test_assercoes_ignora_resto():
    assert saude.assercoes(["oi", "JUCE Assertion failure in a.h:1"]) == ["JUCE Assertion failure in a.h:1"]


def test_assercoes_do_relatorio_so_linha_que_comeca_pelo_jassert():
    texto = ("Bloco A\r\nJUCE Assertion failure in juce_LeakedObjectDetector.h:116\r\n"
             "  !!! Test 3 failed: esperava 'JUCE Assertion failure in a.cpp:1'\r\nAssercoes da JUCE: 1\r\n")
    assert saude.assercoes_do_relatorio(texto) == ["JUCE Assertion failure in juce_LeakedObjectDetector.h:116"]
