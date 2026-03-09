# Arquitetura do Ecossistema skvil-genesis

> Documento vivo — atualizado conforme o sistema evolui.

---

## Visão Geral

O ecossistema é composto por quatro serviços independentes que se comunicam para formar uma plataforma de **segurança, certificação e atendimento de agentes de IA**.

```
┌─────────────────────────────────────────────────────────────────┐
│                     AGENTE DO USUÁRIO                           │
│              (OpenClaw, Telegram, ou qualquer runtime)          │
│                                                                 │
│   ┌──────────────────────────────────┐                          │
│   │         skvil-genesis-skill              │                          │
│   │  plugin público instalado pelo   │                          │
│   │  usuário no seu próprio agente   │                          │
│   │                                  │                          │
│   │  • monitora comportamento        │                          │
│   │  • calcula risk score (EMA, SHA, │                          │
│   │    patterns, etc.)               │                          │
│   │  • exibe alertas ao usuário      │                          │
│   │  • botão "Suporte ao Vivo"       │                          │
│   └──────────────┬───────────────────┘                          │
└──────────────────┼──────────────────────────────────────────────┘
                   │
                   │  usuário clica "Suporte ao Vivo"
                   │  ou skill detecta Risco e notifica
                   ▼
┌─────────────────────────────────────────────────────────────────┐
│                      <PROJECT_DIR>                                   │
│              API principal + Landing Page pública               │
│                                                                 │
│  • gestão de API keys e registros de usuários                   │
│  • billing e planos                                             │
│  • roteamento de requisições entre os serviços                  │
│  • recebe eventos da skvil-genesis-skill                                │
│  • orquestra o pipeline de segurança                            │
│  • solicita agentes à skvil-genesis                               │
└────────────────────────────────┬────────────────────────────────┘
                                 │
               ┌─────────────────┴──────────────────┐
               │                                    │
               ▼                                    ▼
┌──────────────────────────┐        ┌───────────────────────────────┐
│   Pipeline de Segurança  │        │         skvil-genesis            │
│     (não criado ainda)   │        │   github: Skvil-IA/skvil-genesis   │
│                          │        │                                │
│  • análise estática de   │        │  • spawna agentes sob demanda  │
│    skills (SHA, patterns,│        │  • mantém warm pool de agentes │
│    EMA, Risk score...)   │        │    pré-aquecidos               │
│  • pipeline de           │        │  • instala skills em agentes   │
│    certificação          │        │    cobaia para testes          │
│  • instala skills em     │        │  • coleta métricas e           │
│    agentes cobaia via    │        │    comportamentos              │
│    skvil-genesis para      │        │  • destrói cobaias após uso    │
│    testes controlados    │        │                                │
│  • re-testa periodica-   │        └───────────────────────────────┘
│    mente skills já       │
│    certificadas          │
└──────────────────────────┘
```

---

## Fluxo 1 — Suporte ao Vivo

Usuário interage com seu agente (ex: Telegram). A skvil-genesis-skill detecta um risco e exibe alerta com botão de suporte.

```
[usuário no Telegram]
      │ clica "Suporte ao Vivo"
      ▼
[skvil-genesis-skill] ──POST──▶ [<PROJECT_DIR>]
                              │
                              │ "preciso de 1 agente suporte-risco3"
                              ▼
                        [skvil-genesis]
                              │
                   ┌──────────┴──────────┐
                   │                     │
              warm pool?             não tem
                   │                     │
              conecta direto        spawna agente
                   │                suporte-risco3
                   └──────────┬──────────┘
                              │
                              ▼
                    [agente de suporte ativo]
                              │
                    ┌─────────┴──────────┐
                    │                    │
              Opção A                Opção B
         agent-to-agent          canal direto
        (fala com o agente      (fala com o
         do usuário)             humano)
                    │                    │
              ⚠ risco: agente      ✓ mais seguro
              comprometido pode    em caso de
              contaminar suporte   comprometimento
```

**Decisão pendente:** como conectar o agente de suporte ao usuário final de forma segura quando o agente do usuário pode estar comprometido.

---

## Fluxo 2 — Certificação de Skill

Desenvolvedor publica uma skill. O pipeline de segurança a analisa e usa a skvil-genesis para testes em ambiente isolado.

```
[dev publica skill] ──▶ [<PROJECT_DIR>]
                              │
                              ▼
                    [Pipeline de Segurança]
                              │
                    ┌─────────▼──────────┐
                    │  análise estática  │
                    │  SHA, patterns,    │
                    │  EMA, Risk score   │
                    └─────────┬──────────┘
                              │
                    ┌─────────▼──────────┐
                    │   certificação     │
                    │   (multi-etapa)    │
                    │         │          │
                    │         ▼          │
                    │  [skvil-genesis]     │
                    │  spawna cobaia     │
                    │  instala skill     │
                    │  coleta dados      │
                    │  destrói cobaia    │
                    └─────────┬──────────┘
                              │
                    ┌─────────▼──────────┐
                    │  skill certificada │
                    │  recebe selo       │
                    └────────────────────┘
```

---

## Fluxo 3 — Re-certificação Periódica Automática

Skills já certificadas são re-testadas automaticamente pelo sistema para detectar regressões ou novas ameaças.

```
[scheduler] ──▶ [Pipeline de Segurança]
                       │
                       ▼
               [skvil-genesis] — spawna cobaia
                       │
               instala skill (versão atual)
                       │
               executa bateria de testes
                       │
               ┌───────┴────────┐
               │                │
           aprovado          reprovado
               │                │
          mantém selo      revoga certificação
                           notifica dev + usuários
```

---

## Serviços

| Serviço | Repo / Path | Status | Papel |
|---|---|---|---|
| **skvil-genesis-skill** | `Skvil-IA/skvil-genesis-skill` | existe | Plugin público instalado nos agentes dos usuários |
| **<PROJECT_DIR>** | `<PROJECT_DIR>` | existe | API principal, landing page, keys, billing, roteamento |
| **Pipeline de Segurança** | — | **não criado** | Certificação, análise estática, experimentos periódicos |
| **skvil-genesis** | `Skvil-IA/skvil-genesis` | existe | Spawna e gerencia agentes sob demanda |

---

## Questões em Aberto

- [ ] Como conectar o agente de suporte ao usuário final de forma segura quando o agente dele pode estar comprometido? (agent-to-agent vs canal direto)
- [ ] Warm pool: quantos agentes pré-aquecidos por tipo? Política de TTL?
- [ ] Como a skvil-genesis expõe sua API para chamadas programáticas do <PROJECT_DIR> e do Pipeline? (endpoint dedicado, além da web dashboard atual)
- [ ] Skills são instaladas como plugins OpenClaw no container cobaia, ou de outra forma?
- [ ] Onde fica o serviço de Pipeline — processo separado, parte do <PROJECT_DIR>, ou serviço autônomo?
