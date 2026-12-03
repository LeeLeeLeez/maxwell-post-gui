import { useState } from 'react'
import {
  Badge,
  Button,
  Card,
  CardBody,
  CardHeader,
  Dialog,
  Icon,
  Input,
  Page,
  PageHeader,
  Select,
  Switch,
  Table,
  Tabs,
  Textarea,
  toast,
} from 'oink-ui'
import type { TableColumn } from 'oink-ui'

import { api, errText } from '../api'
import type { MatrixComputeResp, MatrixPort, SharedPageProps } from '../types'

const R_UNITS = ['Ω', 'mΩ', 'µΩ']
const L_UNITS = ['H', 'mH', 'µH', 'nH']

function summarizePort(p: MatrixPort): string {
  const sep = p.chain_mode === 'parallel' ? ' ∥ ' : ' — '
  return p.segments
    .map((seg) => {
      const bs = seg.branches.map((br) =>
        br.map(([nm, sg]) => (sg < 0 ? `-${nm}` : nm)).join(' + '),
      )
      return bs.length > 1 ? `(${bs.join(' ∥ ')})` : bs[0] || ''
    })
    .join(sep)
}

interface ParFile {
  path: string
  name: string
  n: number
  points: number
  mtime: string
  point_labels: string[]
}

export default function MatrixPage({ setStatus, setStatusError }: SharedPageProps) {
  const [matrixText, setMatrixText] = useState('')
  const [rUnitIn, setRUnitIn] = useState('Ω')
  const [lUnitIn, setLUnitIn] = useState('µH')
  const [rUnitOut, setRUnitOut] = useState('mΩ')
  const [lUnitOut, setLUnitOut] = useState('µH')
  const [keepUnusedOpen, setKeepUnusedOpen] = useState(true)
  const [names, setNames] = useState<string[]>([])
  const [parseInfo, setParseInfo] = useState('矩阵：未解析')

  const [ports, setPorts] = useState<MatrixPort[]>([])
  const [result, setResult] = useState<MatrixComputeResp | null>(null)
  const [resTab, setResTab] = useState('L')
  const [tPrim, setTPrim] = useState('')
  const [tSec, setTSec] = useState('')

  // 端口编辑弹窗
  const [editIdx, setEditIdx] = useState<number | null>(null)
  const [editName, setEditName] = useState('')
  const [editChain, setEditChain] = useState<'series' | 'parallel'>('series')
  const [editSegsText, setEditSegsText] = useState('')

  // 从 .aedtresults 选 Matrix 结果文件弹窗
  const [parDlg, setParDlg] = useState(false)
  const [parFiles, setParFiles] = useState<ParFile[]>([])
  const [parPath, setParPath] = useState('')
  const [parPtIdx, setParPtIdx] = useState('0')

  const onDemo = async () => {
    try {
      const r = await api.post<MatrixComputeResp & { matrix_text: string; ports: MatrixPort[] }>(
        '/api/matrix/demo',
      )
      setMatrixText(r.matrix_text)
      setPorts(r.ports)
      setNames(r.names)
      setParseInfo(`矩阵：${r.names.length}×${r.names.length}（示例）`)
      setResult(r)
      setTPrim(r.t_equiv?.prim || r.pnames[0] || '')
      setTSec(r.t_equiv?.sec || r.pnames[1] || '')
      setStatus('Matrix 等效：已载入 6 层示例并完成计算')
      toast.success('已载入示例并计算完成')
    } catch (e) {
      toast.danger(errText(e))
    }
  }

  const onImportMatrixFile = async () => {
    try {
      const d = await api.post<{ path: string; canceled: boolean }>('/api/dialog/open', {
        kind: 'matrix',
      })
      if (d.canceled || !d.path) return
      const f = await api.post<{ text: string }>('/api/file/read', { path: d.path })
      setMatrixText(f.text)
      await parseMatrix(f.text)
    } catch (e) {
      toast.danger(errText(e))
    }
  }

  const onPasteMatrix = async () => {
    try {
      const txt = await navigator.clipboard.readText()
      if (!txt.trim()) {
        toast.warning('剪贴板为空')
        return
      }
      setMatrixText(txt)
      await parseMatrix(txt)
    } catch (e) {
      toast.danger(`读取剪贴板失败：${errText(e)}`)
    }
  }

  const parseMatrix = async (txt = matrixText, ru = rUnitIn, lu = lUnitIn) => {
    try {
      const r = await api.post<{ names: string[]; n: number; kind: string }>('/api/matrix/parse', {
        text: txt,
        r_unit: ru,
        l_unit: lu,
      })
      setNames(r.names)
      setParseInfo(`矩阵：${r.n}×${r.n} · ${r.kind}`)
      return true
    } catch (e) {
      setParseInfo(`解析失败：${errText(e)}`)
      toast.danger(errText(e))
      return false
    }
  }

  const onReadFromResults = async () => {
    try {
      const r = await api.get<{ files: ParFile[] }>('/api/matrix/par-files')
      if (!r.files.length) {
        toast.warning('未找到 *_PAR*.sd 文件')
        return
      }
      if (r.files.length === 1 && r.files[0].points <= 1) {
        await loadParFile(r.files[0].path, 0)
        return
      }
      setParFiles(r.files)
      const latest = r.files[r.files.length - 1]
      setParPath(latest.path)
      setParPtIdx(String(Math.max(0, latest.points - 1)))
      setParDlg(true)
    } catch (e) {
      toast.danger(errText(e))
    }
  }

  const loadParFile = async (path: string, ptIndex: number) => {
    try {
      const r = await api.post<{ text: string; names: string[]; n: number; has_r: boolean }>(
        '/api/matrix/par-load',
        { path, point_index: ptIndex, r_unit: rUnitIn, l_unit: lUnitIn },
      )
      setMatrixText(r.text)
      setNames(r.names)
      setParseInfo(`矩阵：${r.n}×${r.n} · ${r.has_r ? 'R+L 双值' : '纯电感'}（结果目录直读）`)
      setParDlg(false)
      toast.success(`已读取 ${r.n}×${r.n} 矩阵`)
    } catch (e) {
      toast.danger(errText(e))
    }
  }

  const onImportPorts = async () => {
    try {
      const d = await api.post<{ path: string; canceled: boolean }>('/api/dialog/open', {
        kind: 'ports',
      })
      if (d.canceled || !d.path) return
      const f = await api.post<{ text: string }>('/api/file/read', { path: d.path })
      const p = await api.post<{ ports: MatrixPort[] }>('/api/matrix/parse-ports', { text: f.text })
      setPorts(p.ports)
      toast.success(`已导入 ${p.ports.length} 个端口定义`)
    } catch (e) {
      toast.danger(errText(e))
    }
  }

  const onExportPorts = async () => {
    if (ports.length === 0) return
    try {
      const d = await api.post<{ path: string; canceled: boolean }>('/api/dialog/save', {
        kind: 'ports',
        name: 'ports.txt',
      })
      if (d.canceled || !d.path) return
      const r = await api.post<{ text: string }>('/api/matrix/ports-text', { ports })
      await api.post('/api/file/write', { path: d.path, text: r.text })
      toast.success(`端口定义已导出：${d.path}`)
    } catch (e) {
      toast.danger(errText(e))
    }
  }

  const openPortEditor = (idx: number) => {
    setEditIdx(idx)
    if (idx < 0) {
      setEditName(`P${ports.length + 1}`)
      setEditChain('series')
      setEditSegsText(names[0] ? `S: ${names[0]}` : '')
    } else {
      const p = ports[idx]
      setEditName(p.name)
      setEditChain(p.chain_mode)
      const lines = p.segments.map(
        (seg) =>
          'S: ' +
          seg.branches
            .map((br) => br.map(([nm, sg]) => (sg < 0 ? `-${nm}` : nm)).join(', '))
            .join(' | '),
      )
      setEditSegsText(lines.join('\n'))
    }
  }

  const savePortEditor = async () => {
    if (!editName.trim()) {
      toast.danger('端口名不能为空')
      return
    }
    const block = `@${editName.trim()} ${editChain === 'parallel' ? '并联' : '串联'}\n${editSegsText}`
    try {
      const r = await api.post<{ ports: MatrixPort[] }>('/api/matrix/parse-ports', { text: block })
      const parsed = r.ports[0]
      if (!parsed) throw new Error('段定义为空')
      setPorts((prev) => {
        if (editIdx === null || editIdx < 0) return [...prev, parsed]
        const next = [...prev]
        next[editIdx] = parsed
        return next
      })
      setEditIdx(null)
    } catch (e) {
      toast.danger(errText(e))
    }
  }

  const runCompute = async (
    nextROut = rUnitOut,
    nextLOut = lUnitOut,
    nextPrim = tPrim,
    nextSec = tSec,
  ) => {
    if (!matrixText.trim()) {
      toast.danger('请先输入或导入 Maxwell 电感矩阵')
      return
    }
    if (ports.length === 0) {
      toast.danger('请先定义至少一个端口')
      return
    }
    try {
      const r = await api.post<MatrixComputeResp>('/api/matrix/compute', {
        matrix_text: matrixText,
        ports,
        r_unit_in: rUnitIn,
        l_unit_in: lUnitIn,
        r_unit_out: nextROut,
        l_unit_out: nextLOut,
        keep_unused_open: keepUnusedOpen,
        t_prim: nextPrim,
        t_sec: nextSec,
      })
      setNames(r.names)
      setParseInfo(`矩阵：${r.names.length}×${r.names.length} · ${r.Rp ? 'R+L 双值' : '纯电感'}`)
      setResult(r)
      if (r.t_equiv) {
        setTPrim(r.t_equiv.prim)
        setTSec(r.t_equiv.sec)
      }
      setStatus(`Matrix 等效计算完成：${r.M} 端口 / ${r.K} 段`)
      toast.success('端口矩阵与 T 型等效计算完成')
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  const onExportCsv = async () => {
    if (!result) return
    try {
      const d = await api.post<{ path: string; canceled: boolean }>('/api/dialog/save', {
        kind: 'csv',
        name: 'port_matrix.csv',
      })
      if (d.canceled || !d.path) return
      await api.post('/api/matrix/export-csv', {
        path: d.path,
        pnames: result.pnames,
        Lp: result.Lp,
        Rp: result.Rp,
        l_unit_out: result.l_unit_out,
        r_unit_out: result.r_unit_out,
      })
      toast.success(`已导出 CSV：${d.path}`)
    } catch (e) {
      toast.danger(errText(e))
    }
  }

  const portColumns: TableColumn<MatrixPort & { idx: number }>[] = [
    { key: 'name', header: '端口名', render: (r) => <strong className="mp-mono">{r.name}</strong> },
    {
      key: 'chain',
      header: '段间连接',
      render: (r) => (
        <Badge tone="neutral" variant="soft">
          {r.chain_mode === 'parallel' ? '并联' : '串联'}
        </Badge>
      ),
    },
    { key: 'segs', header: '拓扑表达式', render: (r) => <span className="mp-mono">{summarizePort(r)}</span> },
    {
      key: 'ops',
      header: '操作',
      render: (r) => (
        <div className="toolbar__group">
          <Button size="sm" variant="ghost" onClick={() => openPortEditor(r.idx)}>
            编辑
          </Button>
          <Button
            size="sm"
            variant="ghost"
            onClick={() => setPorts((prev) => prev.filter((_, i) => i !== r.idx))}
          >
            删除
          </Button>
        </div>
      ),
    },
  ]

  const curParFile = parFiles.find((f) => f.path === parPath)

  return (
    <Page size="full">
      <PageHeader
        title="Matrix 等效"
        description="纯本地 numpy 集总矩阵等效：支持从 .aedtresults 直读 Maxwell Matrix、灵活定义串并联/反接端口，输出端口 L/R 矩阵与两绕组 T 型等效参数。"
      />

      <div className="pg-col">
        {/* ① 矩阵输入 */}
        <Card>
          <CardHeader
            title="① Maxwell 电感矩阵（支持 R+L 双值或纯电感）"
            actions={
              <Badge tone={names.length ? 'success' : 'neutral'} variant="soft">
                {parseInfo}
              </Badge>
            }
          />
          <CardBody>
            <div className="pg-col" style={{ gap: 10 }}>
              <div className="toolbar">
                <Button size="sm" variant="soft" onClick={onImportMatrixFile}>
                  导入矩阵文件…
                </Button>
                <Button size="sm" variant="soft" onClick={onPasteMatrix}>
                  粘贴矩阵
                </Button>
                <Button size="sm" variant="soft" onClick={onReadFromResults}>
                  从结果目录读 Matrix…
                </Button>
                <Button size="sm" variant="ghost" onClick={onDemo}>
                  填入示例
                </Button>
                <span className="toolbar__split" />
                <span className="toolbar__label">输入电阻</span>
                <Select
                  size="sm"
                  value={rUnitIn}
                  onChange={setRUnitIn}
                  options={R_UNITS.map((u) => ({ value: u, label: u }))}
                />
                <span className="toolbar__label">输入电感</span>
                <Select
                  size="sm"
                  value={lUnitIn}
                  onChange={setLUnitIn}
                  options={L_UNITS.map((u) => ({ value: u, label: u }))}
                />
                <Button size="sm" variant="ghost" onClick={() => parseMatrix()}>
                  校验解析
                </Button>
              </div>
              <Textarea
                rows={6}
                value={matrixText}
                onChange={setMatrixText}
                placeholder='每行一个绕组，如：LWindingA_1, 1.412u, 1.181u, ... 或 "0.02, 1.412u"'
                style={{ fontFamily: 'var(--ok-font-mono)', fontSize: 12 }}
              />
            </div>
          </CardBody>
        </Card>

        {/* ② 端口定义 */}
        <Card>
          <CardHeader
            title="② 端口定义"
            actions={
              <div className="toolbar__group">
                <Button size="sm" variant="primary" leading={<Icon name="plus" size={14} />} onClick={() => openPortEditor(-1)}>
                  添加端口
                </Button>
                <Button size="sm" variant="ghost" onClick={onImportPorts}>
                  导入端口…
                </Button>
                <Button size="sm" variant="ghost" disabled={ports.length === 0} onClick={onExportPorts}>
                  导出端口…
                </Button>
              </div>
            }
          />
          <CardBody>
            <div className="pg-col" style={{ gap: 10 }}>
              {ports.length === 0 ? (
                <span className="hint">暂无端口定义，可点击「添加端口」或先点「填入示例」查看语法。</span>
              ) : (
                <Table
                  columns={portColumns}
                  data={ports.map((p, idx) => ({ ...p, idx }))}
                  rowKey={(r) => `${r.name}-${r.idx}`}
                />
              )}

              <div className="toolbar">
                <span className="mp-switch">
                  <Switch checked={keepUnusedOpen} onChange={setKeepUnusedOpen} />
                  未用层开路（否则短路消去）
                </span>
                <span className="toolbar__split" />
                <span className="toolbar__label">输出电阻</span>
                <Select
                  size="sm"
                  value={rUnitOut}
                  onChange={(u) => {
                    setRUnitOut(u)
                    if (result) runCompute(u, lUnitOut, tPrim, tSec)
                  }}
                  options={R_UNITS.map((u) => ({ value: u, label: u }))}
                />
                <span className="toolbar__label">输出电感</span>
                <Select
                  size="sm"
                  value={lUnitOut}
                  onChange={(u) => {
                    setLUnitOut(u)
                    if (result) runCompute(rUnitOut, u, tPrim, tSec)
                  }}
                  options={L_UNITS.map((u) => ({ value: u, label: u }))}
                />
                <span className="toolbar__grow" />
                <Button size="sm" variant="accent" onClick={() => runCompute()}>
                  计算端口矩阵 & T 型等效
                </Button>
                {result && (
                  <Button size="sm" variant="soft" leading={<Icon name="download" size={14} />} onClick={onExportCsv}>
                    导出 CSV…
                  </Button>
                )}
              </div>
            </div>
          </CardBody>
        </Card>

        {/* ③ 计算结果 */}
        {result && (
          <Card>
            <CardHeader
              title={`③ 等效计算结果（${result.M} 端口 / ${result.K} 段）`}
              actions={
                result.unused_layers.length > 0 ? (
                  <Badge tone="warning" variant="soft">
                    未用层：{result.unused_layers.join(', ')}
                  </Badge>
                ) : undefined
              }
            />
            <CardBody>
              <Tabs
                label="矩阵结果"
                value={resTab}
                onChange={setResTab}
                items={[
                  {
                    value: 'L',
                    label: `端口电感矩阵 L (${result.l_unit_out})`,
                    content: (
                      <div style={{ paddingTop: 10, overflowX: 'auto' }}>
                        <Table
                          columns={[
                            {
                              key: 'row',
                              header: `(${result.l_unit_out})`,
                              render: (r: { name: string; vals: number[] }) => (
                                <strong className="mp-mono">{r.name}</strong>
                              ),
                            },
                            ...result.pnames.map((pn, j) => ({
                              key: `c${j}`,
                              header: pn,
                              render: (r: { name: string; vals: number[] }) => (
                                <span className="mp-mono mp-num">{r.vals[j].toPrecision(6)}</span>
                              ),
                            })),
                          ]}
                          data={result.pnames.map((nm, i) => ({ name: nm, vals: result.Lp[i] }))}
                          rowKey={(r) => r.name}
                        />
                      </div>
                    ),
                  },
                  {
                    value: 'R',
                    label: `端口电阻矩阵 R (${result.r_unit_out})`,
                    content: (
                      <div style={{ paddingTop: 10, overflowX: 'auto' }}>
                        {!result.Rp ? (
                          <span className="hint">当前输入为纯电感矩阵，无电阻数据。</span>
                        ) : (
                          <Table
                            columns={[
                              {
                                key: 'row',
                                header: `(${result.r_unit_out})`,
                                render: (r: { name: string; vals: number[] }) => (
                                  <strong className="mp-mono">{r.name}</strong>
                                ),
                              },
                              ...result.pnames.map((pn, j) => ({
                                key: `r${j}`,
                                header: pn,
                                render: (r: { name: string; vals: number[] }) => (
                                  <span className="mp-mono mp-num">{r.vals[j].toPrecision(6)}</span>
                                ),
                              })),
                            ]}
                            data={result.pnames.map((nm, i) => ({ name: nm, vals: result.Rp![i] }))}
                            rowKey={(r) => r.name}
                          />
                        )}
                      </div>
                    ),
                  },
                  {
                    value: 'T',
                    label: '两绕组 T 型等效',
                    content: (
                      <div className="pg-col" style={{ paddingTop: 10, gap: 10 }}>
                        <div className="toolbar">
                          <span className="toolbar__label">原边端口</span>
                          <Select
                            size="sm"
                            value={tPrim}
                            onChange={(v) => {
                              setTPrim(v)
                              runCompute(rUnitOut, lUnitOut, v, tSec)
                            }}
                            options={result.pnames.map((p) => ({ value: p, label: p }))}
                          />
                          <span className="toolbar__label">副边端口</span>
                          <Select
                            size="sm"
                            value={tSec}
                            onChange={(v) => {
                              setTSec(v)
                              runCompute(rUnitOut, lUnitOut, tPrim, v)
                            }}
                            options={result.pnames.map((p) => ({ value: p, label: p }))}
                          />
                        </div>
                        {result.t_equiv ? (
                          <Table
                            columns={[
                              { key: 'param', header: '参数', render: (r) => r.param },
                              {
                                key: 'value',
                                header: '数值',
                                render: (r) => <strong className="mp-mono mp-num">{r.value}</strong>,
                              },
                              {
                                key: 'note',
                                header: '说明',
                                render: (r) => <span className="hint">{r.note}</span>,
                              },
                            ]}
                            data={result.t_equiv.rows}
                            rowKey={(r) => r.param}
                          />
                        ) : (
                          <span className="hint">请选择两个不同的端口以计算 T 型等效参数。</span>
                        )}
                      </div>
                    ),
                  },
                ]}
              />
            </CardBody>
          </Card>
        )}
      </div>

      {/* 端口编辑器弹窗 */}
      <Dialog
        open={editIdx !== null}
        onOpenChange={(o) => !o && setEditIdx(null)}
        title={editIdx !== null && editIdx >= 0 ? '编辑端口' : '添加端口'}
        description="每行代表一个段：逗号分隔串联层，'|' 分隔并联支路，层名前加 '-' 表示反接（如 S: A1, A2 | -A3）"
        size="lg"
      >
        <div className="pg-col" style={{ gap: 10 }}>
          <div className="toolbar">
            <span className="toolbar__label">端口名</span>
            <Input
              size="sm"
              value={editName}
              onChange={setEditName}
              style={{ width: 160 }}
            />
            <span className="toolbar__label">段间连接</span>
            <Select
              size="sm"
              value={editChain}
              onChange={(v) => setEditChain(v as 'series' | 'parallel')}
              options={[
                { value: 'series', label: '段间串联' },
                { value: 'parallel', label: '段间并联' },
              ]}
            />
          </div>
          {names.length > 0 && (
            <div className="toolbar" style={{ gap: 4 }}>
              <span className="toolbar__label">快速插入层：</span>
              {names.slice(0, 16).map((nm) => (
                <Button
                  key={nm}
                  size="sm"
                  variant="ghost"
                  onClick={() =>
                    setEditSegsText((prev) => (prev.trim() ? `${prev.trim()}, ${nm}` : `S: ${nm}`))
                  }
                >
                  {nm}
                </Button>
              ))}
            </div>
          )}
          <Textarea
            rows={6}
            value={editSegsText}
            onChange={setEditSegsText}
            style={{ fontFamily: 'var(--ok-font-mono)', fontSize: 12.5 }}
          />
          <div className="toolbar" style={{ justifyContent: 'flex-end' }}>
            <Button size="sm" variant="ghost" onClick={() => setEditIdx(null)}>
              取消
            </Button>
            <Button size="sm" variant="primary" onClick={savePortEditor}>
              保存端口
            </Button>
          </div>
        </div>
      </Dialog>

      {/* 结果目录 Matrix 文件选择弹窗 */}
      <Dialog
        open={parDlg}
        onOpenChange={setParDlg}
        title="选择 Matrix 结果文件（.aedtresults）"
        description="默认最新文件与最后一个求解点，通常 SOL 编号最大即最终解"
        size="lg"
      >
        <div className="pg-col" style={{ gap: 10 }}>
          <div className="toolbar">
            <span className="toolbar__label">结果文件</span>
            <Select
              size="sm"
              value={parPath}
              onChange={(p) => {
                setParPath(p)
                const f = parFiles.find((x) => x.path === p)
                setParPtIdx(String(Math.max(0, (f?.points || 1) - 1)))
              }}
              options={parFiles.map((f) => ({
                value: f.path,
                label: `${f.name} [${f.n}×${f.n}, ${f.points} 解点, ${f.mtime}]`,
              }))}
            />
          </div>
          {curParFile && curParFile.point_labels.length > 1 && (
            <div className="toolbar">
              <span className="toolbar__label">求解点</span>
              <Select
                size="sm"
                value={parPtIdx}
                onChange={setParPtIdx}
                options={curParFile.point_labels.map((lbl, i) => ({ value: String(i), label: lbl }))}
              />
            </div>
          )}
          <div className="toolbar" style={{ justifyContent: 'flex-end' }}>
            <Button size="sm" variant="ghost" onClick={() => setParDlg(false)}>
              取消
            </Button>
            <Button
              size="sm"
              variant="primary"
              onClick={() => loadParFile(parPath, parseInt(parPtIdx, 10) || 0)}
            >
              读取矩阵
            </Button>
          </div>
        </div>
      </Dialog>
    </Page>
  )
}
