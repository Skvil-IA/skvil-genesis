#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

# Verificar se venv existe
if [ ! -f ".venv/bin/activate" ]; then
    echo "[ERRO] Ambiente virtual nao encontrado. Execute ./install.sh primeiro."
    exit 1
fi

# Ativar venv e iniciar
source .venv/bin/activate
echo "Iniciando skvil-genesis web na porta 8180..."
echo "Acesse: http://0.0.0.0:8180  (ou http://$(hostname -I | awk '{print $1}'):8180 na rede local)"
echo "Pressione Ctrl+C para encerrar."
echo ""
skvil-genesis web
