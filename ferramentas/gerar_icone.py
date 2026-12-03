"""Gera ferramentas/icone.ico (o mesmo desenho do ícone verde da bandeja)."""
import os
import sys

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(AQUI, '..', 'agente'))
from agente_impressao import App  # noqa: E402

img = App.imagem('verde')
img.save(os.path.join(AQUI, 'icone.ico'), sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64)])
print('icone.ico gerado')
