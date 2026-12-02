# ComparadorHD

Consolida o conteúdo de vários HDs (origens) em um HD principal (destino), sem perda de dados.
Windows 11, Python 3.11+, **somente biblioteca padrão** (sem dependências).

## Como usar

```powershell
python run.py            # abre a interface gráfica
python run.py drives     # lista unidades (apenas metadados)
python run.py analisar --principal D: --origens E: F: G:
python run.py copiar   --principal D: --origens E: F: G: --revisei-relatorio --confirmo COPIAR
python run.py reverificar --principal D: --origens E: F: G:
```

Ou dê um duplo clique em `Iniciar.bat`.

### Fluxo obrigatório
1. **Analisar** (somente leitura). Gera relatórios em `%LOCALAPPDATA%\ComparadorHD\relatorios\<data>_analise\`.
2. **Revisar** `resumo.txt`, `conflitos.csv`, `duplicados.csv`, `erros.csv`, `caminhos_diferentes.csv`, `arquivos.csv`.
3. **Iniciar cópia**: o botão só é liberado após uma análise concluída e exige marcar "revisei" e digitar `COPIAR`.
4. Se interromper (cancelar, queda de energia), basta **iniciar a cópia de novo**: ela retoma sem duplicar.
5. Ao final, o programa relê todas as cópias (SHA-256) e gera o relatório `<data>_copia`.

## Regras de classificação (por arquivo de origem)
| Situação no HD principal | Resultado |
|---|---|
| Mesmo caminho e SHA-256 | **IDENTICO** — nada a fazer |
| Caminho inexistente | **AUSENTE** — copia para o mesmo caminho |
| Mesmo caminho, SHA-256 diferente | **CONFLITO** — copia para `_CONFLITOS\<letra_rótulo_série>\<caminho>` |
| Conteúdo já existe em outro caminho do principal | marcado como *caminho diferente*; **copia mesmo assim** (preserva a estrutura) |
| Mesmo SHA-256 em HDs diferentes | marcado como **duplicado** (nunca eliminado) |
| Mesmo caminho e conteúdo em 2+ origens | um único arquivo no destino (é o mesmo caminho); ambas as origens ficam registradas |
| Falha de leitura | **ERRO_LEITURA** — listado; o relatório declara que a consolidação está incompleta |
| Pasta vazia | recriada no destino |

Ignorados e registrados: links/junctions (não são seguidos), `$RECYCLE.BIN`, `System Volume Information`, `RECYCLER` (raiz).

## Garantias de segurança
- Origens abertas apenas em modo `rb`; não há código que apague, renomeie, mova ou grave nelas.
- Toda escrita passa por `comparador_hd/safe_fs.py`: só dentro do HD principal, nunca em origem, nunca sobrescreve
  (`open('xb')` + `os.rename`, que falha se o destino existe).
- Única remoção possível: arquivos temporários `*.cmphd.part` criados pelo próprio programa.
- Sem formatação, sem partições, sem `subprocess` (há testes que verificam isso no código-fonte).
- Cada cópia: grava `.part` → `fsync` → relê e confere SHA-256 → renomeia → restaura data/atributos.
- Se um destino aparecer entre a análise e a cópia, a versão da origem vai para `_CONFLITOS` (nada é sobrescrito).
- Se uma origem mudou depois da análise (SHA-256 diferente), o arquivo **não** é copiado e vira erro.
- Espaço: a cópia é bloqueada se `necessário (em clusters) + margem` > disponível, e interrompida se acabar no meio.
- As letras são confrontadas com o nº de série dos volumes analisados; se mudarem, a cópia é bloqueada.
- Banco, logs e relatórios ficam em disco **local** (`%LOCALAPPDATA%\ComparadorHD`); o programa recusa uma pasta de
  dados dentro de qualquer unidade analisada.
- Logs: `logs\comparador.log` (rotativo) e `logs\operacoes.jsonl` (todas as operações).

## Limitações conhecidas
- A relitura pós-cópia pode vir do cache do Windows; por isso há o botão/comando **Reverificar** (rode-o depois de
  reiniciar ou reconectar o HD para uma leitura "a frio").
- Data de criação, ACLs e fluxos alternativos (ADS) não são copiados; data de modificação e atributos
  (somente leitura/oculto/sistema/arquivo) são preservados.
- Nomes/caminhos muito longos funcionam via prefixo `\\?\`, mas o Explorer pode ter dificuldade com eles.
- Arquivos abertos/bloqueados por outro programa são registrados como não lidos.

## Testes
```powershell
python -m unittest discover -s tests -t .
```
Os testes usam apenas pastas temporárias sintéticas; nenhuma unidade real é acessada.
