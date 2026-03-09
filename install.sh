#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

echo "============================================"
echo "  skvil-genesis — Instalacao de Dependencias"
echo "============================================"
echo ""

# Verificar Python
if ! command -v python3 &>/dev/null; then
    echo "[ERRO] Python 3 nao encontrado. Instale Python 3.11+ e tente novamente."
    exit 1
fi

PYVER=$(python3 --version 2>&1)
echo "[OK] $PYVER encontrado."

# Criar venv se nao existir
if [ ! -d ".venv" ]; then
    echo ""
    echo "Criando ambiente virtual (.venv)..."
    python3 -m venv .venv
    echo "[OK] venv criado."
else
    echo "[OK] venv ja existe."
fi

# Ativar venv e instalar
echo ""
echo "Instalando dependencias..."
source .venv/bin/activate
python -m pip install --upgrade pip setuptools wheel -q
pip install -e .

# Verificar .env
echo ""
if [ ! -f ".env" ]; then
    if [ -f ".env.example" ]; then
        echo "[AVISO] Arquivo .env nao encontrado. Copiando .env.example para .env"
        cp .env.example .env
        echo "        Edite o arquivo .env com suas configuracoes antes de usar."
    else
        echo "[AVISO] Arquivo .env nao encontrado. Crie um com as variaveis necessarias."
    fi
else
    echo "[OK] .env encontrado."
fi

# Criar pasta state se nao existir
mkdir -p state

echo ""
echo "============================================"
echo "  Instalacao concluida com sucesso!"
echo "  Use './start-web.sh' para abrir o dashboard."
echo "  Ou: source .venv/bin/activate && skvil-genesis web"
echo "============================================"
