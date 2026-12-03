import { useEffect, useMemo, useRef, useState } from 'react'
import {
  Button,
  Card,
  CardBody,
  CardHeader,
  Dialog,
  Icon,
  Input,
  Select,
  Switch,
  Textarea,
  toast,
  useOink,
} from 'oink-ui'

import { api, errText } from '../api'

export interface BarChartPanelProps {
  title: string
  subtitle?: string
  unit: string
  labels: string[]
  values: number[]
  defaultFilename?: string
}

const PALETTES: Record<string, string[]> = {
  oink: ['#3b82f6', '#2563eb', '#60a5fa', '#1d4ed8', '#38bdf8', '#818cf8'],
  warm: ['#f97316', '#ef4444', '#f59e0b', '#ec4899', '#eab308', '#fb7185'],
  teal: ['#14b8a6', '#06b6d4', '#10b981', '#0ea5e9', '#22c55e', '#2dd4bf'],
  mono: ['#2563eb'],
}

export default function BarChartPanel({
  title,
  subtitle,
  unit,
  labels,
  values,
  defaultFilename = 'chart.png',
}: BarChartPanelProps) {
  const { resolvedTheme } = useOink()
  const canvasRef = useRef<HTMLCanvasElement | null>(null)

  const [chartTitle, setChartTitle] = useState(title)
  const [yLabel, setYLabel] = useState(unit)
  const [palette, setPalette] = useState('oink')
  const [showValues, setShowValues] = useState(true)
  const [showGrid, setShowGrid] = useState(true)
  const [sortDesc, setSortDesc] = useState(false)
  const [rotateLabels, setRotateLabels] = useState(true)
  const [customLabels, setCustomLabels] = useState<string[] | null>(null)
  const [labelDlg, setLabelDlg] = useState(false)
  const [labelDraft, setLabelDraft] = useState('')

  useEffect(() => {
    setChartTitle(title)
  }, [title])

  useEffect(() => {
    setYLabel(unit)
  }, [unit])

  useEffect(() => {
    setCustomLabels(null)
  }, [labels.join('|')])

  const displayPairs = useMemo(() => {
    const activeLabels =
      customLabels && customLabels.length === labels.length ? customLabels : labels
    const pairs = activeLabels.map((l, i) => ({ label: l, value: values[i] ?? 0 }))
    if (sortDesc) {
      pairs.sort((a, b) => b.value - a.value)
    }
    return pairs
  }, [labels, values, customLabels, sortDesc])

  const total = useMemo(() => displayPairs.reduce((s, p) => s + p.value, 0), [displayPairs])

  useEffect(() => {
    const cv = canvasRef.current
    if (!cv) return
    const dpr = window.devicePixelRatio || 2
    const W = 980
    const H = 440
    cv.width = W * dpr
    cv.height = H * dpr
    const ctx = cv.getContext('2d')
    if (!ctx) return
    ctx.scale(dpr, dpr)

    const isDark = resolvedTheme === 'dark'
    const bg = isDark ? '#14151a' : '#ffffff'
    const fg = isDark ? '#f1f3f5' : '#18191f'
    const fg2 = isDark ? '#a0a6b3' : '#5b616e'
    const grid = isDark ? 'rgba(255,255,255,0.08)' : 'rgba(15,23,42,0.08)'
    const axis = isDark ? 'rgba(255,255,255,0.22)' : 'rgba(15,23,42,0.22)'

    ctx.fillStyle = bg
    ctx.fillRect(0, 0, W, H)

    // 标题
    ctx.fillStyle = fg
    ctx.font = '600 16px "Segoe UI", "Microsoft YaHei", sans-serif'
    ctx.textAlign = 'left'
    ctx.fillText(chartTitle, 24, 30)

    if (subtitle) {
      ctx.fillStyle = fg2
      ctx.font = '400 12px "Segoe UI", "Microsoft YaHei", sans-serif'
      ctx.fillText(subtitle, 24, 50)
    }

    ctx.fillStyle = fg2
    ctx.font = '500 12.5px Consolas, monospace'
    ctx.textAlign = 'right'
    ctx.fillText(`Σ = ${total.toPrecision(5)} ${unit}   (N = ${displayPairs.length})`, W - 24, 30)

    const padL = 74
    const padR = 26
    const padT = subtitle ? 70 : 54
    const padB = rotateLabels ? 105 : 54
    const plotW = W - padL - padR
    const plotH = H - padT - padB

    if (displayPairs.length === 0) {
      ctx.fillStyle = fg2
      ctx.font = '400 14px "Segoe UI", "Microsoft YaHei", sans-serif'
      ctx.textAlign = 'center'
      ctx.fillText('暂无图表数据', W / 2, H / 2)
      return
    }

    const maxVal = Math.max(...displayPairs.map((p) => p.value), 1e-12) * 1.15
    const ticks = 5

    // 网格与 Y 轴刻度
    ctx.font = '400 11.5px Consolas, monospace'
    ctx.textAlign = 'right'
    for (let i = 0; i <= ticks; i++) {
      const frac = i / ticks
      const y = padT + plotH * (1 - frac)
      const val = maxVal * frac
      if (showGrid && i > 0) {
        ctx.strokeStyle = grid
        ctx.lineWidth = 1
        ctx.beginPath()
        ctx.moveTo(padL, y)
        ctx.lineTo(W - padR, y)
        ctx.stroke()
      }
      ctx.fillStyle = fg2
      ctx.fillText(val === 0 ? '0' : val.toPrecision(3), padL - 10, y + 4)
    }

    // Y 轴单位
    ctx.save()
    ctx.translate(18, padT + plotH / 2)
    ctx.rotate(-Math.PI / 2)
    ctx.textAlign = 'center'
    ctx.fillStyle = fg2
    ctx.font = '500 12px "Segoe UI", "Microsoft YaHei", sans-serif'
    ctx.fillText(yLabel, 0, 0)
    ctx.restore()

    // 坐标轴
    ctx.strokeStyle = axis
    ctx.lineWidth = 1.2
    ctx.beginPath()
    ctx.moveTo(padL, padT)
    ctx.lineTo(padL, padT + plotH)
    ctx.lineTo(W - padR, padT + plotH)
    ctx.stroke()

    // 柱子
    const n = displayPairs.length
    const slot = plotW / n
    const barW = Math.min(54, Math.max(10, slot * 0.62))
    const colors = PALETTES[palette] || PALETTES.oink

    displayPairs.forEach((p, i) => {
      const cx = padL + slot * (i + 0.5)
      const h = (p.value / maxVal) * plotH
      const x = cx - barW / 2
      const y = padT + plotH - h
      const r = Math.min(6, barW / 3, h)

      ctx.fillStyle = colors[i % colors.length]
      ctx.beginPath()
      ctx.moveTo(x, padT + plotH)
      ctx.lineTo(x, y + r)
      ctx.quadraticCurveTo(x, y, x + r, y)
      ctx.lineTo(x + barW - r, y)
      ctx.quadraticCurveTo(x + barW, y, x + barW, y + r)
      ctx.lineTo(x + barW, padT + plotH)
      ctx.closePath()
      ctx.fill()

      if (showValues) {
        ctx.fillStyle = fg
        ctx.font = '600 11px Consolas, monospace'
        ctx.textAlign = 'center'
        ctx.fillText(p.value.toPrecision(4), cx, Math.max(padT + 10, y - 6))
      }

      // X 标签
      ctx.save()
      ctx.fillStyle = fg2
      ctx.font = '400 11.5px "Segoe UI", "Microsoft YaHei", sans-serif'
      if (rotateLabels) {
        ctx.translate(cx, padT + plotH + 10)
        ctx.rotate(-Math.PI / 4.5)
        ctx.textAlign = 'right'
        ctx.fillText(p.label.slice(0, 22), 0, 0)
      } else {
        ctx.textAlign = 'center'
        ctx.fillText(p.label.slice(0, 14), cx, padT + plotH + 18)
      }
      ctx.restore()
    })
  }, [displayPairs, chartTitle, subtitle, yLabel, unit, palette, showValues, showGrid, rotateLabels, resolvedTheme, total])

  const onCopyPng = async () => {
    const cv = canvasRef.current
    if (!cv) return
    try {
      const blob: Blob | null = await new Promise((res) => cv.toBlob(res, 'image/png'))
      if (!blob) throw new Error('生成图片失败')
      await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })])
      toast.success('图表已复制到剪贴板')
    } catch (e) {
      toast.danger(`复制失败（请尝试保存 PNG）：${errText(e)}`)
    }
  }

  const onSavePng = async () => {
    const cv = canvasRef.current
    if (!cv) return
    try {
      const d = await api.post<{ path: string; canceled: boolean }>('/api/dialog/save', {
        kind: 'png',
        name: defaultFilename,
      })
      if (d.canceled || !d.path) return
      const dataUrl = cv.toDataURL('image/png')
      await api.post('/api/save-png', { path: d.path, data_url: dataUrl })
      toast.success(`已保存：${d.path}`)
    } catch (e) {
      toast.danger(errText(e))
    }
  }

  const openLabelEditor = () => {
    const cur = customLabels && customLabels.length === labels.length ? customLabels : labels
    setLabelDraft(cur.join('\n'))
    setLabelDlg(true)
  }

  const applyLabels = () => {
    const lines = labelDraft.split(/\r?\n/)
    if (lines.length !== labels.length) {
      toast.danger(`行数不匹配：需要 ${labels.length} 行，当前 ${lines.length} 行`)
      return
    }
    setCustomLabels(lines.map((s, i) => s.trim() || labels[i]))
    setLabelDlg(false)
    toast.success('柱标签已更新')
  }

  return (
    <Card>
      <CardHeader
        title="柱状图预览与导出"
        actions={
          <div className="toolbar__group">
            <Button size="sm" variant="ghost" leading={<Icon name="edit" size={14} />} onClick={openLabelEditor}>
              编辑标签
            </Button>
            <Button size="sm" variant="soft" leading={<Icon name="copy" size={14} />} onClick={onCopyPng}>
              复制图片
            </Button>
            <Button size="sm" variant="primary" leading={<Icon name="download" size={14} />} onClick={onSavePng}>
              保存 PNG…
            </Button>
          </div>
        }
      />
      <CardBody>
        <div className="pg-col" style={{ gap: 10 }}>
          <div className="toolbar">
            <span className="toolbar__label">标题</span>
            <Input
              size="sm"
              value={chartTitle}
              onChange={setChartTitle}
              style={{ width: 230 }}
            />
            <span className="toolbar__label">Y 轴</span>
            <Input
              size="sm"
              value={yLabel}
              onChange={setYLabel}
              style={{ width: 110 }}
            />
            <span className="toolbar__label">配色</span>
            <Select
              size="sm"
              value={palette}
              onChange={setPalette}
              options={[
                { value: 'oink', label: 'Oink 蓝' },
                { value: 'warm', label: '暖色系' },
                { value: 'teal', label: '青绿系' },
                { value: 'mono', label: '纯蓝单色' },
              ]}
            />
            <span className="mp-switch">
              <Switch checked={showValues} onChange={setShowValues} />
              数值
            </span>
            <span className="mp-switch">
              <Switch checked={showGrid} onChange={setShowGrid} />
              网格
            </span>
            <span className="mp-switch">
              <Switch checked={rotateLabels} onChange={setRotateLabels} />
              斜排标签
            </span>
            <span className="mp-switch">
              <Switch checked={sortDesc} onChange={setSortDesc} />
              按值降序
            </span>
          </div>
          <div className="chart-wrap">
            <canvas ref={canvasRef} />
          </div>
        </div>
      </CardBody>

      <Dialog
        open={labelDlg}
        onOpenChange={setLabelDlg}
        title="自定义柱标签"
        description={`每行对应一根柱子（共 ${labels.length} 行），留空则恢复默认名`}
        size="md"
      >
        <div className="pg-col" style={{ gap: 10 }}>
          <Textarea rows={10} value={labelDraft} onChange={setLabelDraft} />
          <div className="toolbar" style={{ justifyContent: 'flex-end' }}>
            <Button
              size="sm"
              variant="ghost"
              onClick={() => {
                setCustomLabels(null)
                setLabelDlg(false)
              }}
            >
              恢复默认
            </Button>
            <Button size="sm" variant="primary" onClick={applyLabels}>
              应用标签
            </Button>
          </div>
        </div>
      </Dialog>
    </Card>
  )
}
