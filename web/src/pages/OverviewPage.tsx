import { useEffect, useMemo, useState } from 'react'
import {
  Badge,
  Button,
  Card,
  CardBody,
  CardHeader,
  Icon,
  Input,
  Page,
  PageHeader,
  Switch,
  Tabs,
  confirm,
  toast,
} from 'oink-ui'

import { api, errText } from '../api'
import StackPanel from '../components/StackPanel'
import type { SharedPageProps, SolvePoint } from '../types'

type SubTab = 'sections' | 'exprs' | 'reports' | 'fplots'

export default function OverviewPage({
  state,
  busy,
  setStatus,
  setStatusError,
  refreshState,
}: SharedPageProps) {
  const [pyPath, setPyPath] = useState('')
  const [sub, setSub] = useState<SubTab>('sections')
  const [secStack, setSecStack] = useState<string[]>([])
  const [exprStack, setExprStack] = useState<string[]>([])
  const [repStack, setRepStack] = useState<string[]>([])
  const [fpStack, setFpStack] = useState<string[]>([])
  const [saveSec, setSaveSec] = useState(true)
  const [saveExpr, setSaveExpr] = useState(true)
  const [saveRep, setSaveRep] = useState(true)
  const [saveFp, setSaveFp] = useState(true)
  const [fpScaleMin, setFpScaleMin] = useState('0')
  const [fpScaleMax, setFpScaleMax] = useState('1e8')
  const [fpScaleLvl, setFpScaleLvl] = useState('10')
  const [expanded, setExpanded] = useState<Record<string, boolean>>({})

  useEffect(() => {
    if (state?.summary?.python !== undefined) {
      setPyPath(state.summary.python)
    }
  }, [state?.summary?.python])

  const scan = state?.scan || {}
  const sections = (scan.sections && scan.sections.length > 0 ? scan.sections : scan.sheets) || []
  const exprs = scan.expressions || []
  const reports = scan.reports || []
  const fplots = scan.fplots || scan.fieldplots || []
  const setups = useMemo(() => {
    const s = scan.setups || []
    if (s.length > 0) return s
    return Object.keys(scan.varcols || {}).length > 0 ? ['Setup1'] : []
  }, [scan.setups, scan.varcols])
  const varcols = scan.varcols || {}
  const varsolved = scan.varsolved || {}
  const unsolved = useMemo(() => new Set(scan.varunsolved || []), [scan.varunsolved])
  const freqs = varcols.Freq || []
  const params = useMemo(() => Object.keys(varcols).filter((k) => k !== 'Freq'), [varcols])
  const curSp = state?.solve_point || null

  const firstPins = useMemo(() => {
    const out: [string, string][] = []
    for (const p of params) {
      const vals = varcols[p] || []
      const sol = varsolved[p] || []
      let pick = ''
      for (const v of vals) {
        if (unsolved.has(p) || (sol.length > 0 && !sol.includes(String(v)))) continue
        pick = String(v)
        break
      }
      if (!pick && vals.length > 0) pick = String(vals[0])
      if (pick) out.push([p, pick])
    }
    return out
  }, [params, varcols, varsolved, unsolved])

  const selectSolvePoint = async (sp: SolvePoint) => {
    try {
      await api.post('/api/solve-point', { solve_point: sp })
      setStatus(`求解点已切换：${sp.label}`)
      await refreshState()
    } catch (e) {
      setStatusError(errText(e))
    }
  }

  const expandAll = (open: boolean) => {
    const next: Record<string, boolean> = {}
    for (const s of setups) {
      next[`s:${s}`] = open
      for (const f of freqs.length ? freqs : ['']) {
        next[`f:${s}:${f}`] = open
        for (const p of params) {
          next[`p:${s}:${f}:${p}`] = open
        }
      }
    }
    setExpanded(next)
  }

  const isOpen = (key: string, def = true) => (key in expanded ? expanded[key] : def)
  const toggleOpen = (key: string, def = true) =>
    setExpanded((prev) => ({ ...prev, [key]: !(key in prev ? prev[key] : def) }))

  const onBrowsePy = async () => {
    try {
      const d = await api.post<{ path: string; canceled: boolean }>('/api/dialog/open', {
        kind: 'python',
      })
      if (!d.canceled && d.path) {
        setPyPath(d.path)
        // 选完自动保存并生效，避免必须再点一次「保存设置」
        const r = await api.post<{ exists: boolean }>('/api/config', { python: d.path })
        toast.success(r.exists ? '已选中并保存 PyAEDT 解释器' : '已保存（提示：该路径文件不存在）')
        await refreshState()
      }
    } catch (e) {
      toast.danger(errText(e))
    }
  }

  const onSavePy = async () => {
    try {
      const r = await api.post<{ exists: boolean }>('/api/config', { python: pyPath })
      toast.success(r.exists ? '已保存 PyAEDT 解释器' : '已保存（提示：当前路径文件不存在）')
      await refreshState()
    } catch (e) {
      toast.danger(errText(e))
    }
  }

  const runAction = async (
    title: string,
    desc: string,
    endpoint: string,
    payload: Record<string, any>,
    clearFn: () => void,
  ) => {
    const ok = await confirm({ title, description: desc, confirmText: '确认执行' })
    if (!ok) return
    try {
      await api.post(endpoint, payload)
      clearFn()
      setStatus(`正在执行：${title}…`)
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  const runFplotScale = async (mode: 'limits' | 'auto') => {
    if (fpStack.length === 0) return
    const lvl = Math.max(2, parseInt(fpScaleLvl.trim() || '10', 10) || 10)
    let desc = `恢复 Auto 自动量程（色阶 ${lvl}）`
    const payload: Record<string, any> = {
      names: fpStack,
      mode,
      levels: lvl,
      save: saveFp,
    }
    if (mode === 'limits') {
      const smin = parseFloat(fpScaleMin.trim() || '0')
      const smax = parseFloat(fpScaleMax.trim())
      if (!Number.isFinite(smin) || !Number.isFinite(smax)) {
        toast.danger(`Scale 参数无效（Min=${fpScaleMin}, Max=${fpScaleMax}）`)
        return
      }
      if (smax <= smin) {
        toast.danger(`Scale 上限必须大于下限（Min=${smin}, Max=${smax}）`)
        return
      }
      payload.min = smin
      payload.max = smax
      desc = `Use Limits：${smin} ~ ${smax}（色阶 ${lvl}，保留原单位）`
    }
    const ok = await confirm({
      title: '确认 — 批量修改场图 Scale',
      description: `将把已入栈的 ${fpStack.length} 个场图的 Scale 设为：${desc}。只改色标显示范围，不动几何、网格与已求解结果。`,
      confirmText: mode === 'limits' ? '批量设 Scale' : '恢复 Auto',
    })
    if (!ok) return
    try {
      await api.post('/api/fplotscale', payload)
      setStatus(`正在批量修改 ${fpStack.length} 个场图的 Scale…`)
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  return (
    <Page size="full">
      <PageHeader
        title="总览 / 扫描"
        description="配置 PyAEDT 解释器、选择求解点，并集中管理当前激活设计的剖面、场计算器变量、报表与场图。"
      />

      <div className="pg-col">
        {/* 环境设置 + 求解点 */}
        <div className="pg-grid--2">
          <Card>
            <CardHeader
              title="环境设置（PyAEDT 解释器）"
              actions={
                <Badge tone={state?.summary?.python_exists ? 'success' : 'warning'} variant="soft">
                  {state?.summary?.python_exists ? '路径有效' : '未找到'}
                </Badge>
              }
            />
            <CardBody>
              <div className="pg-col" style={{ gap: 10 }}>
                <div className="toolbar">
                  <Input
                    size="sm"
                    value={pyPath}
                    onChange={setPyPath}
                    placeholder="指向带 PyAEDT 的 env\\Scripts\\python.exe"
                    style={{ flex: '1 1 220px' }}
                  />
                  <Button size="sm" variant="soft" onClick={onBrowsePy}>
                    浏览…
                  </Button>
                  <Button size="sm" variant="primary" onClick={onSavePy}>
                    保存设置
                  </Button>
                </div>
                <div className="hint">
                  铁律：① 只操作 AEDT 当前激活的设计，不切工程不切坐标系；② 剖面强制 Non-model，不清空结果；③
                  保存前后比对结果目录指纹，异常即拒绝保存。
                </div>
              </div>
            </CardBody>
          </Card>

          <Card>
            <CardHeader
              title="求解点（Setup ▸ Freq ▸ 参数 ▸ 取值）"
              actions={
                <div className="toolbar__group">
                  <Button size="sm" variant="ghost" onClick={() => expandAll(true)}>
                    全部展开
                  </Button>
                  <Button size="sm" variant="ghost" onClick={() => expandAll(false)}>
                    全部折叠
                  </Button>
                </div>
              }
            />
            <CardBody>
              <div className="pg-col" style={{ gap: 8 }}>
                <div className="hint">
                  当前生效：
                  <strong className="mp-mono" style={{ color: 'var(--ok-text)' }}>
                    {curSp ? curSp.label : '单点解 / 默认（未选择）'}
                  </strong>
                </div>
                <div className="sp-tree">
                  {setups.length === 0 && (
                    <span className="hint" style={{ padding: 8 }}>
                      单点解 / 无扫频（扫描后自动列出）
                    </span>
                  )}
                  {setups.map((s) => {
                    const sKey = `s:${s}`
                    const sOpen = isOpen(sKey, true)
                    return (
                      <div key={s}>
                        <div className="sp-node" onClick={() => toggleOpen(sKey, true)}>
                          <Icon name={sOpen ? 'chevron-down' : 'chevron-right'} size={14} />
                          <span className="mp-mono">{s}</span>
                        </div>
                        {sOpen &&
                          (freqs.length ? freqs : ['']).map((f) => {
                            const fKey = `f:${s}:${f}`
                            const fOpen = isOpen(fKey, params.length <= 1)
                            const fLabel = f || '（单频点）'
                            const freqSp: SolvePoint = {
                              setup: s,
                              freq: f,
                              pins: f ? [['Freq', f]] : [],
                              label: [s, f ? `Freq=${f}` : '单频点'].join(' · '),
                            }
                            const comboPins: [string, string][] = [
                              ...(f ? ([['Freq', f]] as [string, string][]) : []),
                              ...firstPins,
                            ]
                            const comboSp: SolvePoint = {
                              setup: s,
                              freq: f,
                              pins: comboPins,
                              label: [s, ...comboPins.map(([k, v]) => `${k}=${v}`)].join(' · '),
                            }
                            return (
                              <div key={fKey} style={{ paddingLeft: 18 }}>
                                <div
                                  className={`sp-node${curSp?.label === freqSp.label ? ' sp-node--active' : ''}`}
                                  onClick={() => {
                                    if (params.length === 0) selectSolvePoint(freqSp)
                                    else toggleOpen(fKey, params.length <= 1)
                                  }}
                                >
                                  {params.length > 0 && (
                                    <Icon name={fOpen ? 'chevron-down' : 'chevron-right'} size={14} />
                                  )}
                                  <span className="mp-mono">{fLabel}</span>
                                </div>
                                {fOpen && params.length > 0 && (
                                  <div style={{ paddingLeft: 18 }}>
                                    <div
                                      className={`sp-node${curSp?.label === comboSp.label ? ' sp-node--active' : ''}`}
                                      onClick={() => selectSolvePoint(comboSp)}
                                    >
                                      <span>
                                        ▣ 全部参数首值：{firstPins.map(([k, v]) => `${k}=${v}`).join(', ')}
                                      </span>
                                    </div>
                                    {params.map((p) => {
                                      const pKey = `p:${s}:${f}:${p}`
                                      const pOpen = isOpen(pKey, false)
                                      const vals = varcols[p] || []
                                      const sol = varsolved[p] || []
                                      return (
                                        <div key={pKey}>
                                          <div className="sp-node" onClick={() => toggleOpen(pKey, false)}>
                                            <Icon name={pOpen ? 'chevron-down' : 'chevron-right'} size={14} />
                                            <span>
                                              {p}
                                              {unsolved.has(p) ? '（未求解）' : ''}
                                            </span>
                                          </div>
                                          {pOpen && (
                                            <div style={{ paddingLeft: 18 }}>
                                              {vals.map((v) => {
                                                const vs = String(v)
                                                const isUnsol =
                                                  !unsolved.has(p) && sol.length > 0 && !sol.includes(vs)
                                                const pins: [string, string][] = [
                                                  ...(f ? ([['Freq', f]] as [string, string][]) : []),
                                                  [p, vs],
                                                ]
                                                const sp: SolvePoint = {
                                                  setup: s,
                                                  freq: f,
                                                  pins,
                                                  label: [s, ...pins.map(([k, x]) => `${k}=${x}`)].join(' · '),
                                                }
                                                return (
                                                  <div
                                                    key={vs}
                                                    className={`sp-node${curSp?.label === sp.label ? ' sp-node--active' : ''}`}
                                                    onClick={() => selectSolvePoint(sp)}
                                                  >
                                                    <span className="mp-mono">
                                                      {vs}
                                                      {isUnsol ? '（未求解）' : ''}
                                                    </span>
                                                  </div>
                                                )
                                              })}
                                            </div>
                                          )}
                                        </div>
                                      )
                                    })}
                                  </div>
                                )}
                              </div>
                            )
                          })}
                      </div>
                    )
                  })}
                </div>
              </div>
            </CardBody>
          </Card>
        </div>

        {/* 4 个对象管理子页签 */}
        <Card>
          <CardBody>
            <Tabs
              label="对象与结果管理"
              value={sub}
              onChange={(v) => setSub(v as SubTab)}
              items={[
                {
                  value: 'sections',
                  label: `剖面管理 (${sections.length})`,
                  content: (
                    <div className="pg-col" style={{ paddingTop: 10 }}>
                      <StackPanel
                        leftTitle="全部剖面（Sheets）"
                        rightTitle="已入栈（待删除 / 加 OLD_ 前缀）"
                        candidates={sections}
                        showCopperToggle={false}
                        stack={secStack}
                        onChange={setSecStack}
                      />
                      <div className="toolbar">
                        <span className="hint">
                          Non-model 剖面片体；重命名加 OLD_ 前缀可保留历史剖面避免命名冲突。
                        </span>
                        <span className="toolbar__grow" />
                        <span className="mp-switch">
                          <Switch checked={saveSec} onChange={setSaveSec} />
                          操作后保存工程
                        </span>
                        <Button
                          size="sm"
                          variant="soft"
                          disabled={busy || secStack.length === 0}
                          onClick={() =>
                            runAction(
                              '添加 OLD_ 前缀',
                              `为已入栈的 ${secStack.length} 个剖面添加 OLD_ 前缀？`,
                              '/api/oldprefix',
                              { objects: secStack, save: saveSec },
                              () => setSecStack([]),
                            )
                          }
                        >
                          添加 OLD_ 前缀
                        </Button>
                        <Button
                          size="sm"
                          variant="danger"
                          disabled={busy || secStack.length === 0}
                          onClick={() =>
                            runAction(
                              '删除选中剖面',
                              `确认删除 ${secStack.length} 个 Non-model 剖面？`,
                              '/api/delsheets',
                              { objects: secStack, save: saveSec },
                              () => setSecStack([]),
                            )
                          }
                        >
                          删除选中剖面
                        </Button>
                      </div>
                    </div>
                  ),
                },
                {
                  value: 'exprs',
                  label: `场计算器变量 (${exprs.length})`,
                  content: (
                    <div className="pg-col" style={{ paddingTop: 10 }}>
                      <StackPanel
                        leftTitle="全部场计算器表达式"
                        rightTitle="待删除（已入栈）"
                        candidates={exprs}
                        showCopperToggle={false}
                        prefixOptions={['OhmicLoss_', 'I_sec_']}
                        stack={exprStack}
                        onChange={setExprStack}
                      />
                      <div className="toolbar">
                        <span className="hint">
                          ⚠ 只删表达式，不动几何与网格；被报表引用的变量删掉后该报表将取不到数。
                        </span>
                        <span className="toolbar__grow" />
                        <span className="mp-switch">
                          <Switch checked={saveExpr} onChange={setSaveExpr} />
                          删除后保存工程
                        </span>
                        <Button
                          size="sm"
                          variant="danger"
                          disabled={busy || exprStack.length === 0}
                          onClick={() =>
                            runAction(
                              '删除场计算器变量',
                              `确认删除 ${exprStack.length} 个场计算器表达式？`,
                              '/api/dropvars',
                              {
                                names: exprStack.map((x) => x.split('=')[0].trim()),
                                save: saveExpr,
                              },
                              () => setExprStack([]),
                            )
                          }
                        >
                          删除选中变量
                        </Button>
                      </div>
                    </div>
                  ),
                },
                {
                  value: 'reports',
                  label: `Report 报表 (${reports.length})`,
                  content: (
                    <div className="pg-col" style={{ paddingTop: 10 }}>
                      <StackPanel
                        leftTitle="全部 Maxwell 报表"
                        rightTitle="待删除（已入栈）"
                        candidates={reports}
                        showCopperToggle={false}
                        stack={repStack}
                        onChange={setRepStack}
                      />
                      <div className="toolbar">
                        <span className="hint">只删除 Maxwell 报表定义，不影响求解数据。</span>
                        <span className="toolbar__grow" />
                        <span className="mp-switch">
                          <Switch checked={saveRep} onChange={setSaveRep} />
                          删除后保存工程
                        </span>
                        <Button
                          size="sm"
                          variant="danger"
                          disabled={busy || repStack.length === 0}
                          onClick={() =>
                            runAction(
                              '删除 Maxwell 报表',
                              `确认删除 ${repStack.length} 个报表？`,
                              '/api/delreports',
                              { names: repStack, save: saveRep },
                              () => setRepStack([]),
                            )
                          }
                        >
                          删除选中报表
                        </Button>
                      </div>
                    </div>
                  ),
                },
                {
                  value: 'fplots',
                  label: `场图 (${fplots.length})`,
                  content: (
                    <div className="pg-col" style={{ paddingTop: 10 }}>
                      <StackPanel
                        leftTitle="全部 FieldsReporter 场图"
                        rightTitle="已入栈（待改 Scale / 删除）"
                        candidates={fplots}
                        showCopperToggle={false}
                        stack={fpStack}
                        onChange={setFpStack}
                      />
                      <div className="toolbar">
                        <span className="toolbar__label">批量改 Scale（当前单位，J 默认 A/m²）</span>
                        <span className="toolbar__label">Min</span>
                        <Input
                          size="sm"
                          value={fpScaleMin}
                          onChange={setFpScaleMin}
                          style={{ width: 88 }}
                        />
                        <span className="toolbar__label">Max</span>
                        <Input
                          size="sm"
                          value={fpScaleMax}
                          onChange={setFpScaleMax}
                          style={{ width: 108 }}
                        />
                        <span className="toolbar__label">色阶</span>
                        <Input
                          size="sm"
                          value={fpScaleLvl}
                          onChange={setFpScaleLvl}
                          style={{ width: 64 }}
                        />
                        <Button
                          size="sm"
                          variant="accent"
                          disabled={busy || fpStack.length === 0}
                          onClick={() => runFplotScale('limits')}
                        >
                          批量设 Scale ({fpStack.length})
                        </Button>
                        <Button
                          size="sm"
                          variant="soft"
                          disabled={busy || fpStack.length === 0}
                          onClick={() => runFplotScale('auto')}
                        >
                          恢复 Auto
                        </Button>
                      </div>
                      <div className="toolbar">
                        <span className="hint">只改色标显示范围或删除场图叠加显示，不改动网格与已求解结果。</span>
                        <span className="toolbar__grow" />
                        <span className="mp-switch">
                          <Switch checked={saveFp} onChange={setSaveFp} />
                          操作后保存工程
                        </span>
                        <Button
                          size="sm"
                          variant="danger"
                          disabled={busy || fpStack.length === 0}
                          onClick={() =>
                            runAction(
                              '删除场图',
                              `确认删除 ${fpStack.length} 个场图？`,
                              '/api/delfplots',
                              { names: fpStack, save: saveFp },
                              () => setFpStack([]),
                            )
                          }
                        >
                          删除选中场图
                        </Button>
                      </div>
                    </div>
                  ),
                },
              ]}
            />
          </CardBody>
        </Card>
      </div>
    </Page>
  )
}
