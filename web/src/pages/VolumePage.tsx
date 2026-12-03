import { useMemo, useState } from 'react'
import {
  Badge,
  Button,
  Card,
  CardBody,
  CardHeader,
  Input,
  Page,
  PageHeader,
  Segmented,
  Select,
  Switch,
  toast,
} from 'oink-ui'

import type { SharedPageProps, StackTargetKey } from '../types'

const TARGET_OPTIONS: { value: StackTargetKey; label: string }[] = [
  { value: 'temp', label: '温度赋值' },
  { value: 'ohmic', label: 'Ohmic Loss 积分' },
  { value: 'current', label: '电流积分' },
  { value: 'jplot', label: '电流密度场图' },
  { value: 'barloss', label: '损耗柱状图' },
]

function coordDev(c: number, c0: number): number {
  const denom = Math.max(Math.abs(c0), 1e-6)
  return (Math.abs(c - c0) / denom) * 100
}

export default function VolumePage({
  state,
  sortMode,
  setSortMode,
  sortedCopper,
  pushToStack,
  navigate,
}: SharedPageProps) {
  const [refQuery, setRefQuery] = useState('')
  const [refName, setRefName] = useState('')
  const [matchVol, setMatchVol] = useState(true)
  const [volTol, setVolTol] = useState('5')
  const [matchXY, setMatchXY] = useState(false)
  const [xyTol, setXyTol] = useState('5')
  const [matchSort, setMatchSort] = useState<'dev' | 'vol' | 'z'>('dev')
  const [matchDir, setMatchDir] = useState<'asc' | 'desc'>('asc')
  const [matchTarget, setMatchTarget] = useState<StackTargetKey>('temp')
  const [matchResults, setMatchResults] = useState<{ name: string; vol: number; z: number; dev: number }[]>([])

  const [zLo, setZLo] = useState('')
  const [zHi, setZHi] = useState('')
  const [zNoVia, setZNoVia] = useState(true)
  const [zTarget, setZTarget] = useState<StackTargetKey>('temp')
  const [zResults, setZResults] = useState<{ name: string; z: number; vol: number }[]>([])

  const copper = state?.scan?.copper || []
  const vols = state?.scan?.volumes || {}
  const centers = state?.scan?.centers || {}

  const refOptions = useMemo(() => {
    const q = refQuery.trim().toLowerCase()
    const list = q ? copper.filter((c) => c.toLowerCase().includes(q)) : copper
    return list.slice(0, 300).map((c) => ({ value: c, label: c }))
  }, [copper, refQuery])

  const onRunMatch = () => {
    const ref = refName || refOptions[0]?.value || ''
    if (!ref) {
      toast.danger('请先选择参照体')
      return
    }
    if (!matchVol && !matchXY) {
      toast.danger('请至少开启「按体积」或「按 X/Y 坐标」之一')
      return
    }
    const v0 = vols[ref]
    const c0 = centers[ref]
    const vt = parseFloat(volTol)
    const xyt = parseFloat(xyTol)
    if (matchVol && (v0 === undefined || !Number.isFinite(vt))) {
      toast.danger('参照体缺少体积数据或体积容差格式无效')
      return
    }
    if (matchXY && (!c0 || !Number.isFinite(xyt))) {
      toast.danger('参照体缺少中心坐标数据或 XY 容差格式无效')
      return
    }
    const hits: { name: string; vol: number; z: number; dev: number }[] = []
    for (const nm of copper) {
      const v = vols[nm]
      const c = centers[nm]
      let dv = 0
      if (matchVol) {
        if (v === undefined || !v0) continue
        dv = (Math.abs(v - v0) / Math.abs(v0)) * 100
        if (dv > vt) continue
      }
      let dxy = 0
      if (matchXY) {
        if (!c || !c0) continue
        dxy = Math.max(coordDev(c[0], c0[0]), coordDev(c[1], c0[1]))
        if (dxy > xyt) continue
      }
      hits.push({
        name: nm,
        vol: v ?? 0,
        z: c ? c[2] : 0,
        dev: Math.max(dv, dxy),
      })
    }
    hits.sort((a, b) => {
      const d =
        matchSort === 'vol' ? a.vol - b.vol : matchSort === 'z' ? a.z - b.z : a.dev - b.dev
      return matchDir === 'desc' ? -d : d
    })
    setMatchResults(hits)
    toast.success(`匹配筛选命中 ${hits.length} 个 copper 实体`)
  }

  const onRunZFilter = () => {
    const lo = zLo.trim() === '' ? null : parseFloat(zLo)
    const hi = zHi.trim() === '' ? null : parseFloat(zHi)
    if ((zLo.trim() !== '' && !Number.isFinite(lo)) || (zHi.trim() !== '' && !Number.isFinite(hi))) {
      toast.danger('Z 阈值必须为数字或留空')
      return
    }
    const hits: { name: string; z: number; vol: number }[] = []
    for (const nm of copper) {
      if (zNoVia && nm.toLowerCase().includes('via')) continue
      const c = centers[nm]
      if (!c) continue
      const z = c[2]
      if (lo !== null && z < lo) continue
      if (hi !== null && z > hi) continue
      hits.push({ name: nm, z, vol: vols[nm] ?? 0 })
    }
    hits.sort((a, b) => a.z - b.z)
    setZResults(hits)
    toast.success(`Z 坐标筛选命中 ${hits.length} 个实体`)
  }

  const pushAndNotify = (target: StackTargetKey, items: string[]) => {
    if (items.length === 0) {
      toast.danger('结果列表为空')
      return
    }
    pushToStack(target, items)
    const label = TARGET_OPTIONS.find((o) => o.value === target)?.label || target
    toast.success(`已将 ${items.length} 个实体入栈到「${label}」`)
    navigate(target)
  }

  return (
    <Page size="full">
      <PageHeader
        title="体积排序 / 匹配"
        description="按体积全局重排候选池，或按参照体体积/XY 坐标容差、Z 坐标区间批量筛选同类实体并一键入栈到目标功能页。"
      />

      <div className="pg-grid--3">
        {/* 第 1 列：按体积排序 */}
        <Card>
          <CardHeader
            title="copper 按体积排序"
            actions={
              <Badge tone="neutral" variant="soft">
                {sortedCopper.length} 个
              </Badge>
            }
          />
          <CardBody>
            <div className="pg-col" style={{ gap: 10 }}>
              <Segmented
                size="sm"
                value={sortMode}
                onChange={(v) => setSortMode(v as 'default' | 'asc' | 'desc')}
                options={[
                  { value: 'default', label: '默认' },
                  { value: 'asc', label: '升序 小→大' },
                  { value: 'desc', label: '降序 大→小' },
                ]}
              />
              <span className="hint">
                同步重排全站各功能页候选池顺序（体积取自扫描阶段 GetObjectVolume）。
              </span>
              <div className="stack-list" style={{ height: 340 }}>
                {sortedCopper.length === 0 && (
                  <span className="hint" style={{ padding: 14, textAlign: 'center' }}>
                    请先点击「扫描当前设计」
                  </span>
                )}
                {sortedCopper.map((nm) => (
                  <div
                    key={nm}
                    className="stack-item"
                    onClick={() => setRefName(nm)}
                    title="点击设为中间列的参照体"
                  >
                    <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {nm}
                    </span>
                    <span className="stack-item__meta">
                      {vols[nm] !== undefined ? vols[nm].toPrecision(4) : '-'}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          </CardBody>
        </Card>

        {/* 第 2 列：匹配筛选 */}
        <Card>
          <CardHeader
            title="匹配筛选（偏差 ≤ 容差）"
            actions={
              <Badge tone={matchResults.length ? 'accent' : 'neutral'} variant="soft">
                命中 {matchResults.length}
              </Badge>
            }
          />
          <CardBody>
            <div className="pg-col" style={{ gap: 8 }}>
              <div className="toolbar">
                <Input
                  size="sm"
                  value={refQuery}
                  onChange={setRefQuery}
                  placeholder="搜索参照体…"
                  style={{ flex: '1 1 110px' }}
                />
                <Select
                  size="sm"
                  value={refName}
                  placeholder="选参照体…"
                  options={refOptions}
                  onChange={setRefName}
                />
              </div>

              <div className="toolbar" style={{ flexWrap: 'nowrap' }}>
                <span className="mp-switch">
                  <Switch checked={matchVol} onChange={setMatchVol} />
                  按体积容差 ±
                </span>
                <Input
                  size="sm"
                  value={volTol}
                  onChange={setVolTol}
                  style={{ width: 68 }}
                />
                <span className="toolbar__label">%</span>
              </div>

              <div className="toolbar" style={{ flexWrap: 'nowrap' }}>
                <span className="mp-switch">
                  <Switch checked={matchXY} onChange={setMatchXY} />
                  按 X/Y 容差 ±
                </span>
                <Input
                  size="sm"
                  value={xyTol}
                  onChange={setXyTol}
                  style={{ width: 68 }}
                />
                <span className="toolbar__label">%</span>
              </div>

              <div className="toolbar">
                <Select
                  size="sm"
                  value={matchSort}
                  onChange={(v) => setMatchSort(v as 'dev' | 'vol' | 'z')}
                  options={[
                    { value: 'dev', label: '按偏差' },
                    { value: 'vol', label: '按体积' },
                    { value: 'z', label: '按 Z 坐标' },
                  ]}
                />
                <Select
                  size="sm"
                  value={matchDir}
                  onChange={(v) => setMatchDir(v as 'asc' | 'desc')}
                  options={[
                    { value: 'asc', label: '正序' },
                    { value: 'desc', label: '逆序' },
                  ]}
                />
                <Button size="sm" variant="accent" onClick={onRunMatch}>
                  筛选匹配
                </Button>
              </div>

              <div className="stack-list" style={{ height: 228 }}>
                {matchResults.length === 0 && (
                  <span className="hint" style={{ padding: 14, textAlign: 'center' }}>
                    选择参照体后点击「筛选匹配」
                  </span>
                )}
                {matchResults.map((r) => (
                  <div key={r.name} className="stack-item">
                    <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {r.name}
                    </span>
                    <span className="stack-item__meta">
                      ±{r.dev.toFixed(2)}% · z={r.z.toFixed(2)}
                    </span>
                  </div>
                ))}
              </div>

              <div className="toolbar">
                <span className="toolbar__label">全部入栈到</span>
                <Select
                  size="sm"
                  value={matchTarget}
                  onChange={(v) => setMatchTarget(v as StackTargetKey)}
                  options={TARGET_OPTIONS}
                />
                <Button
                  size="sm"
                  variant="soft"
                  disabled={matchResults.length === 0}
                  onClick={() => pushAndNotify(matchTarget, matchResults.map((r) => r.name))}
                >
                  入栈
                </Button>
              </div>
            </div>
          </CardBody>
        </Card>

        {/* 第 3 列：Z 坐标筛选 */}
        <Card>
          <CardHeader
            title="Z 坐标筛选（bbox 中心 z）"
            actions={
              <Badge tone={zResults.length ? 'accent' : 'neutral'} variant="soft">
                命中 {zResults.length}
              </Badge>
            }
          />
          <CardBody>
            <div className="pg-col" style={{ gap: 8 }}>
              <div className="toolbar">
                <span className="toolbar__label">z ≥</span>
                <Input
                  size="sm"
                  value={zLo}
                  onChange={setZLo}
                  placeholder="留空不限"
                  style={{ width: 88 }}
                />
                <span className="toolbar__label">z ≤</span>
                <Input
                  size="sm"
                  value={zHi}
                  onChange={setZHi}
                  placeholder="留空不限"
                  style={{ width: 88 }}
                />
              </div>

              <div className="toolbar">
                <span className="mp-switch">
                  <Switch checked={zNoVia} onChange={setZNoVia} />
                  排除名字含 via
                </span>
                <span className="toolbar__grow" />
                <Button size="sm" variant="accent" onClick={onRunZFilter}>
                  筛选实体
                </Button>
              </div>

              <span className="hint">按实体包围盒中心 Z 坐标过滤同一 PCB 层的导体。</span>

              <div className="stack-list" style={{ height: 244 }}>
                {zResults.length === 0 && (
                  <span className="hint" style={{ padding: 14, textAlign: 'center' }}>
                    填写 Z 范围后点击「筛选实体」
                  </span>
                )}
                {zResults.map((r) => (
                  <div key={r.name} className="stack-item">
                    <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {r.name}
                    </span>
                    <span className="stack-item__meta">z={r.z.toFixed(3)}</span>
                  </div>
                ))}
              </div>

              <div className="toolbar">
                <span className="toolbar__label">全部入栈到</span>
                <Select
                  size="sm"
                  value={zTarget}
                  onChange={(v) => setZTarget(v as StackTargetKey)}
                  options={TARGET_OPTIONS}
                />
                <Button
                  size="sm"
                  variant="soft"
                  disabled={zResults.length === 0}
                  onClick={() => pushAndNotify(zTarget, zResults.map((r) => r.name))}
                >
                  入栈
                </Button>
              </div>
            </div>
          </CardBody>
        </Card>
      </div>
    </Page>
  )
}
