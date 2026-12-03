import { useMemo, useState } from 'react'
import { Button, Card, CardBody, Input, Page, PageHeader, Switch, confirm, toast } from 'oink-ui'

import { api, errText } from '../api'
import StackPanel from '../components/StackPanel'
import type { SharedPageProps } from '../types'

export default function JPlotPage({
  state,
  busy,
  sortedObjects,
  stacks,
  setStack,
  setStatus,
  setStatusError,
}: SharedPageProps) {
  const [mag, setMag] = useState(true)
  const [vector, setVector] = useState(true)
  const [phase, setPhase] = useState('90deg')
  const [surfaceOnly, setSurfaceOnly] = useState(true)
  const [save, setSave] = useState(true)
  const [useScale, setUseScale] = useState(true)
  const [scaleMin, setScaleMin] = useState('0')
  const [scaleMax, setScaleMax] = useState('1e8')
  const [scaleLevels, setScaleLevels] = useState('10')
  const [autoView, setAutoView] = useState(true)

  const copperSet = useMemo(() => new Set(state?.scan?.copper || []), [state?.scan?.copper])
  const stack = stacks.jplot

  const onCreate = async () => {
    if (stack.length === 0) return
    if (!mag && !vector) {
      toast.danger('请至少开启 Mag_J 或 Vector_J 之一')
      return
    }
    let scaleDesc = 'Auto（默认）'
    let sminNum = 0
    let smaxNum = 1e8
    let slvlNum = 10
    if (useScale) {
      sminNum = parseFloat(scaleMin.trim() || '0')
      smaxNum = parseFloat(scaleMax.trim())
      slvlNum = Math.max(2, parseInt(scaleLevels.trim() || '10', 10) || 10)
      if (!Number.isFinite(sminNum) || !Number.isFinite(smaxNum)) {
        toast.danger(`Scale 参数无效（Min=${scaleMin}, Max=${scaleMax}）`)
        return
      }
      if (smaxNum <= sminNum) {
        toast.danger(`Scale 上限必须大于下限（Min=${sminNum}, Max=${smaxNum}）`)
        return
      }
      scaleDesc = `Use Limits：${sminNum} ~ ${smaxNum} A/m²（色阶 ${slvlNum}）`
    }
    const types = [...(mag ? ['Mag_J'] : []), ...(vector ? ['Vector_J'] : [])].join(' + ')
    const viewDesc = autoView ? '，建图后切至 Top 绕 Z -90° 视图' : ''
    const ok = await confirm({
      title: '确认创建电流密度场图',
      description: `将为 ${stack.length} 个实体创建 ${types}（相位 ${phase}，${surfaceOnly ? '纯表面' : '体绘制'}，色标 Scale：${scaleDesc}${viewDesc}）。`,
      confirmText: '创建',
    })
    if (!ok) return
    try {
      await api.post('/api/jplot', {
        objects: stack,
        mag,
        vector,
        phase,
        surface_only: surfaceOnly,
        use_scale: useScale,
        scale_min: sminNum,
        scale_max: smaxNum,
        scale_levels: slvlNum,
        view_preset: autoView ? 'top_zm90' : '',
        save,
      })
      setStatus(`正在创建 J 场图（${stack.length} 个实体）…`)
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  const onAdjustView = async (preset: 'top_zm90' | 'top') => {
    try {
      await api.post('/api/vieworient', { preset, fit: true })
      setStatus(
        preset === 'top_zm90'
          ? '正在切换 AEDT 视图：Top + 绕 Z 轴 -90°（逆时针 90°）…'
          : '正在切换 AEDT 视图：标准 Top…',
      )
    } catch (e) {
      const msg = errText(e)
      setStatusError(msg)
      toast.danger(msg)
    }
  }

  return (
    <Page size="full">
      <PageHeader
        title="电流密度场图"
        description="批量在 FieldsReporter 中为入栈实体创建 Mag_J / Vector_J 场图（支持纯表面绘制 Plot on surface only）。"
      />

      <Card>
        <CardBody>
          <div className="pg-col" style={{ gap: 12 }}>
            <StackPanel
              leftTitle="候选实体"
              rightTitle="已入栈（待建 J 场图）"
              candidates={sortedObjects}
              copperSet={copperSet}
              stack={stack}
              onChange={(next) => setStack('jplot', next)}
            />

            <div className="toolbar">
              <span className="mp-switch">
                <Switch checked={mag} onChange={setMag} />
                Mag_J
              </span>
              <span className="mp-switch">
                <Switch checked={vector} onChange={setVector} />
                Vector_J
              </span>
              <span className="toolbar__split" />
              <span className="toolbar__label">相位</span>
              <Input
                size="sm"
                value={phase}
                onChange={setPhase}
                style={{ width: 100 }}
              />
              <span className="mp-switch">
                <Switch checked={surfaceOnly} onChange={setSurfaceOnly} />
                纯表面场图（Plot on surface only）
              </span>
              <span className="mp-switch">
                <Switch checked={save} onChange={setSave} />
                创建后保存工程
              </span>
            </div>

            <div className="toolbar">
              <span className="mp-switch">
                <Switch checked={useScale} onChange={setUseScale} />
                固定 Scale（A/m²）
              </span>
              <span className="toolbar__label">Min</span>
              <Input
                size="sm"
                value={scaleMin}
                onChange={setScaleMin}
                disabled={!useScale}
                style={{ width: 88 }}
              />
              <span className="toolbar__label">Max</span>
              <Input
                size="sm"
                value={scaleMax}
                onChange={setScaleMax}
                disabled={!useScale}
                style={{ width: 108 }}
              />
              <span className="toolbar__label">色阶</span>
              <Input
                size="sm"
                value={scaleLevels}
                onChange={setScaleLevels}
                disabled={!useScale}
                style={{ width: 64 }}
              />
              <span className="hint">（取消勾选则保持 Auto；已有场图也可在「总览 / 扫描 → 场图」批量修改）</span>
            </div>

            <div className="toolbar">
              <span className="mp-switch">
                <Switch checked={autoView} onChange={setAutoView} />
                建图后自动切视图（Top + 绕 Z 轴 -90°）
              </span>
              <span className="toolbar__split" />
              <Button size="sm" variant="soft" disabled={busy} onClick={() => onAdjustView('top_zm90')}>
                调整视图：Top 绕 Z -90°
              </Button>
              <Button size="sm" variant="ghost" disabled={busy} onClick={() => onAdjustView('top')}>
                恢复标准 Top
              </Button>
              <span className="hint">（画面逆时针转 90° 并自动 FitAll，自动还原工作坐标系、不影响求解结果）</span>
            </div>

            <div className="toolbar">
              <span className="hint">场图名 = 实体名（Vector 为 实体名_V）；文件夹 = Mag_J / Vector_J</span>
              <span className="toolbar__grow" />
              <Button size="sm" variant="accent" disabled={busy || stack.length === 0} onClick={onCreate}>
                创建 J 场图 ({stack.length})
              </Button>
            </div>
          </div>
        </CardBody>
      </Card>
    </Page>
  )
}
