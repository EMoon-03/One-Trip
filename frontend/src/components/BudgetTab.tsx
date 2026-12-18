import { useEffect, useRef, useState, type CSSProperties, type FormEvent } from 'react'
import {
  useCreateExpense,
  useDeleteExpense,
  useExpenses,
  useItinerary,
  useSummary,
  useUpdateExpense,
} from '../api/hooks'
import type { Expense, ExpenseCategory, ExpenseCreate, Trip, TripSummary } from '../api/types'
import { categoryColor, formatDate, formatMoney, label, todayISO } from '../utils'
import { pendingKey, usePendingDeletes } from '../pendingDeletes'
import { useToast } from './Toast'
import { AddPanel, Icon, ListSkeleton } from './ui'

const CATEGORIES: ExpenseCategory[] = [
  'flights',
  'lodging',
  'food',
  'activities',
  'transport',
  'shopping',
  'other',
]


const lineColor = (category: string) => ({ '--c': categoryColor(category) }) as CSSProperties

const formFrom = (expense?: Expense) => ({
  description: expense?.description ?? '',
  amount: expense ? String(expense.amount) : '',
  category: expense?.category ?? ('food' as ExpenseCategory),
  spend_date: expense?.spend_date ?? todayISO(),
  is_planned: expense?.is_planned ?? false,
  activity_id: expense?.activity_id ? String(expense.activity_id) : '',
})

/** Add an expense (no `expense`) or edit one. Editing also lets you flip planned → paid. */
function ExpenseForm({ trip, expense, onClose }: { trip: Trip; expense?: Expense; onClose: () => void }) {
  const editing = expense !== undefined
  const createExpense = useCreateExpense(trip.id)
  const updateExpense = useUpdateExpense(trip.id)
  const { data: itinerary = [] } = useItinerary(trip.id)

  const [form, setForm] = useState(() => formFrom(expense))
  const [error, setError] = useState<string | null>(null)

  type Form = ReturnType<typeof formFrom>
  const set = <K extends keyof Form>(key: K, value: Form[K]) => setForm((f) => ({ ...f, [key]: value }))

  const valid = form.description.trim() && Number(form.amount) > 0
  const pending = createExpense.isPending || updateExpense.isPending

  const submit = (e: FormEvent) => {
    e.preventDefault()
    if (!valid) return
    setError(null)
    const body: ExpenseCreate = {
      description: form.description,
      amount: Number(form.amount),
      category: form.category,
      spend_date: form.spend_date,
      is_planned: form.is_planned,
      activity_id: form.activity_id ? Number(form.activity_id) : null,
    }
    const onError = (err: Error) => setError(err.message)
    if (editing) updateExpense.mutate({ id: expense.id, body }, { onSuccess: onClose, onError })
    else createExpense.mutate(body, { onSuccess: () => setForm(formFrom()), onError })
  }

  return (
    <form onSubmit={submit} onKeyDown={(e) => e.key === 'Escape' && onClose()}>
      <h2 className="panel-title">{editing ? 'Edit expense' : 'Add an expense'}</h2>
      <div className="form-grid">
        <label className="field">
          Description
          <input
            value={form.description}
            onChange={(e) => set('description', e.target.value)}
            placeholder="Omakase deposit"
            autoFocus
          />
        </label>
        <label className="field">
          Amount ({trip.base_currency})
          <input
            type="number"
            inputMode="decimal"
            min="0"
            step="0.01"
            value={form.amount}
            onChange={(e) => set('amount', e.target.value)}
            placeholder="0.00"
          />
        </label>
        <label className="field">
          Category
          <select value={form.category} onChange={(e) => set('category', e.target.value as ExpenseCategory)}>
            {CATEGORIES.map((c) => (
              <option key={c} value={c}>
                {label(c)}
              </option>
            ))}
          </select>
        </label>
        <label className="field">
          Date
          <input type="date" value={form.spend_date} onChange={(e) => set('spend_date', e.target.value)} />
        </label>
        <label className="field">
          <span>
            For a stop <span className="hint">optional</span>
          </span>
          <select value={form.activity_id} onChange={(e) => set('activity_id', e.target.value)}>
            <option value="">None</option>
            {itinerary.map((item) => (
              <option key={item.id} value={item.id}>
                {item.title}
              </option>
            ))}
          </select>
        </label>
        <label className="check-field">
          <input
            type="checkbox"
            checked={form.is_planned}
            onChange={(e) => set('is_planned', e.target.checked)}
          />
          Planned, not paid yet
        </label>
      </div>
      {error && <p className="form-error">{error}</p>}
      <div className="form-actions">
        <button type="submit" className="btn primary" disabled={!valid || pending}>
          {editing ? 'Save changes' : 'Add expense'}
        </button>
        <button type="button" className="btn" onClick={onClose}>
          {editing ? 'Cancel' : 'Close'}
        </button>
      </div>
    </form>
  )
}

/** Horizontal bars per category: solid = spent, faded = planned. */
function CategoryBars({ summary, currency }: { summary: TripSummary; currency: string }) {
  const max = Math.max(...summary.by_category.map((c) => c.spent + c.planned), 1)
  return (
    <div className="chart-box">
      <h2 className="section-title">By category</h2>
      <div className="legend">
        <span>
          <i className="swatch" /> Spent
        </span>
        <span>
          <i className="swatch planned" /> Planned
        </span>
      </div>
      <ul className="cat-bars">
        {summary.by_category.map((c) => (
          <li key={c.category} className="cat-bar" style={lineColor(c.category)}>
            <span>{label(c.category)}</span>
            <span className="cat-bar-track" aria-hidden="true">
              <span className="cat-bar-spent" style={{ width: `${(c.spent / max) * 100}%` }} />
              <span className="cat-bar-planned" style={{ width: `${(c.planned / max) * 100}%` }} />
            </span>
            <span className="cat-bar-amt">
              {formatMoney(c.spent + c.planned, currency)}
              {c.planned > 0 && <small>{formatMoney(c.planned, currency)} planned</small>}
            </span>
          </li>
        ))}
      </ul>
    </div>
  )
}

/** Width of an element, kept current as it resizes. */
function useWidth<T extends HTMLElement>() {
  const ref = useRef<T>(null)
  const [width, setWidth] = useState(0)
  useEffect(() => {
    const el = ref.current
    if (!el) return
    const ro = new ResizeObserver(([entry]) => setWidth(entry.contentRect.width))
    ro.observe(el)
    return () => ro.disconnect()
  }, [])
  return [ref, width] as const
}

/** Cumulative spending as a stepped area, with the budget as a dashed line.
 * Plain SVG: Recharts drew this one chart for ~100 kB gzipped; the whole tab
 * is now ~3 kB. Colours are CSS variables, so light and dark just work. */
function SpendChart({ summary, currency }: { summary: TripSummary; currency: string }) {
  const [boxRef, boxWidth] = useWidth<HTMLDivElement>()
  const [hover, setHover] = useState<number | null>(null)
  const data = summary.daily_spend
  const n = data.length

  // Round the axis up to a friendly step (…, 500, 1000, 2000, 2500, 5000, …)
  // and always leave room for the budget line.
  const last = data.at(-1)?.cumulative ?? 0
  const top = Math.max(summary.total_budget, last, 1) * 1.05
  const magnitude = 10 ** Math.floor(Math.log10(top / 4))
  const step = [1, 2, 2.5, 5, 10].map((m) => m * magnitude).find((s) => s * 4 >= top) ?? magnitude * 10
  const ticks = [0, step, step * 2, step * 3, step * 4]

  const H = 240
  const pad = { left: 60, right: 8, top: 8, bottom: 26 }
  const plotW = Math.max(boxWidth - pad.left - pad.right, 1)
  const plotH = H - pad.top - pad.bottom
  const x = (i: number) => pad.left + (n <= 1 ? plotW / 2 : (i / (n - 1)) * plotW)
  const y = (v: number) => pad.top + plotH - (v / (step * 4)) * plotH

  // Step-after: the total holds until the next day with spending.
  let line = ''
  if (n === 1) line = `M${pad.left},${y(data[0].cumulative)}H${pad.left + plotW}`
  else if (n > 1) {
    line = `M${x(0)},${y(data[0].cumulative)}`
    for (let i = 1; i < n; i++) line += `H${x(i)}V${y(data[i].cumulative)}`
  }
  const area = n ? `${line}V${y(0)}H${n === 1 ? pad.left : x(0)}Z` : ''

  // Date labels at least ~76 px apart; always the first and last.
  const every = Math.max(1, Math.ceil(n / Math.max(1, Math.floor(plotW / 76))))
  const labelled = data.map((_, i) => i).filter((i) => i % every === 0 || i === n - 1)
  if (labelled.length > 1 && x(n - 1) - x(labelled.at(-2)!) < 76) labelled.splice(-2, 1)
  const shortDate = (iso: string) => formatDate(iso).replace(/^[^,]*,\s*/, '')

  const pick = (clientX: number, svg: SVGSVGElement) => {
    const left = svg.getBoundingClientRect().left
    const i = n <= 1 ? 0 : Math.round(((clientX - left - pad.left) / plotW) * (n - 1))
    setHover(Math.min(n - 1, Math.max(0, i)))
  }
  const point = hover === null ? null : data[hover]
  const budgetLabel = summary.total_budget > 0 ? ` of a ${formatMoney(summary.total_budget, currency)} budget` : ''

  return (
    <div className="chart-box">
      <h2 className="section-title">Spending over time</h2>
      <div className="spend-chart" ref={boxRef}>
        {boxWidth > 0 && (
          <svg
            width={boxWidth}
            height={H}
            role="img"
            aria-label={`Spent so far: ${formatMoney(last, currency)}${budgetLabel}`}
            tabIndex={0}
            onMouseMove={(e) => pick(e.clientX, e.currentTarget)}
            onMouseLeave={() => setHover(null)}
            onKeyDown={(e) => {
              if (e.key === 'ArrowRight') setHover((h) => Math.min(n - 1, (h ?? -1) + 1))
              if (e.key === 'ArrowLeft') setHover((h) => Math.max(0, (h ?? n) - 1))
              if (e.key === 'Escape') setHover(null)
            }}
            onBlur={() => setHover(null)}
          >
            {ticks.map((t) => (
              <g key={t}>
                <line x1={pad.left} x2={pad.left + plotW} y1={y(t)} y2={y(t)} stroke="var(--line)" />
                <text x={pad.left - 8} y={y(t) + 4} textAnchor="end" className="axis-text">
                  {formatMoney(t, currency)}
                </text>
              </g>
            ))}
            {labelled.map((i) => (
              <text key={data[i].date} x={x(i)} y={H - 6} textAnchor={n > 1 && i === n - 1 ? 'end' : n > 1 && i === 0 ? 'start' : 'middle'} className="axis-text">
                {shortDate(data[i].date)}
              </text>
            ))}
            {summary.total_budget > 0 && (
              <g>
                <line
                  x1={pad.left}
                  x2={pad.left + plotW}
                  y1={y(summary.total_budget)}
                  y2={y(summary.total_budget)}
                  stroke="var(--line-strong)"
                  strokeDasharray="4 4"
                />
                <text x={pad.left + plotW - 4} y={y(summary.total_budget) + 14} textAnchor="end" className="axis-text budget-label">
                  Budget
                </text>
              </g>
            )}
            <path d={area} fill="var(--ink)" fillOpacity={0.06} />
            <path d={line} fill="none" stroke="var(--ink)" strokeWidth={2} />
            {point && (
              <g>
                <line x1={x(hover!)} x2={x(hover!)} y1={pad.top} y2={pad.top + plotH} stroke="var(--line-strong)" />
                <circle cx={x(hover!)} cy={y(point.cumulative)} r={4} fill="var(--ink)" />
              </g>
            )}
          </svg>
        )}
        {point && (
          <div
            className="chart-tip"
            role="status"
            style={{ left: Math.min(Math.max(x(hover!), 70), Math.max(boxWidth - 70, 70)) }}
          >
            <span className="chart-tip-date">{formatDate(point.date)}</span>
            <span>Spent so far: {formatMoney(point.cumulative, currency)}</span>
          </div>
        )}
      </div>
    </div>
  )
}

export default function BudgetTab({ trip }: { trip: Trip }) {
  const { data: summary } = useSummary(trip.id)
  const { data: allExpenses = [], isLoading } = useExpenses(trip.id)
  const { undoableDelete } = useToast()
  const pending = usePendingDeletes()
  const expenses = allExpenses.filter((e) => !pending.has(pendingKey('expense', e.id)))
  const { data: itinerary = [] } = useItinerary(trip.id)
  const deleteExpense = useDeleteExpense(trip.id)
  const [editingId, setEditingId] = useState<number | null>(null)

  const cur = trip.base_currency
  const stopById = new Map(itinerary.map((item) => [item.id, item]))

  return (
    <div className="tab-body">
      {summary && (
        <div className="stats">
          <div className="stat">
            <p className="stat-label">Budget</p>
            <p className="stat-num">{formatMoney(summary.total_budget, cur)}</p>
          </div>
          <div className="stat">
            <p className="stat-label">Spent</p>
            <p className="stat-num">{formatMoney(summary.total_spent, cur)}</p>
          </div>
          <div className="stat">
            <p className="stat-label">Planned</p>
            <p className="stat-num">{formatMoney(summary.total_planned, cur)}</p>
          </div>
          <div className="stat">
            <p className="stat-label">{summary.remaining < 0 ? 'Over budget' : 'Left to spend'}</p>
            <p className={summary.remaining < 0 ? 'stat-num neg' : 'stat-num'}>
              {formatMoney(Math.abs(summary.remaining), cur)}
            </p>
          </div>
        </div>
      )}

      {summary && summary.by_category.length > 0 && (
        <div className="budget-grid">
          <CategoryBars summary={summary} currency={cur} />
          {summary.daily_spend.length > 0 && <SpendChart summary={summary} currency={cur} />}
        </div>
      )}

      <section>
        <h2 className="section-title">
          Expenses{expenses.length > 0 && <span className="count">{expenses.length}</span>}
        </h2>
        {isLoading && <ListSkeleton rows={4} />}
        {!isLoading && expenses.length === 0 && (
          <p className="empty">No expenses yet. Add bookings as you make them, or plan costs ahead of time.</p>
        )}
        {expenses.length > 0 && (
          <ul className="list">
            {expenses.map((expense) => {
              const stop = expense.activity_id ? stopById.get(expense.activity_id) : undefined
              if (editingId === expense.id) {
                return (
                  <li key={expense.id} className="list-row is-editing">
                    <div className="panel">
                      <ExpenseForm trip={trip} expense={expense} onClose={() => setEditingId(null)} />
                    </div>
                  </li>
                )
              }
              return (
                <li key={expense.id} className={expense.is_planned ? 'list-row is-planned' : 'list-row'}>
                  <span className="expense-date">{formatDate(expense.spend_date)}</span>
                  <div className="row-main">
                    <p className="row-title">{expense.description}</p>
                    <p className="row-sub">
                      <span className="cat" style={lineColor(expense.category)}>
                        {label(expense.category)}
                      </span>
                      <span className="expense-date-inline">{formatDate(expense.spend_date)}</span>
                      {stop && <span>For {stop.title}</span>}
                    </p>
                  </div>
                  <span className="expense-amt">
                    {formatMoney(expense.amount, expense.currency)}
                    {expense.is_planned && <small>Planned</small>}
                  </span>
                  <div className="row-actions">
                    <button
                      type="button"
                      className="icon-btn edit"
                      aria-label={`Edit ${expense.description}`}
                      title="Edit expense"
                      onClick={() => setEditingId(expense.id)}
                    >
                      <Icon name="edit" size={15} />
                    </button>
                    <button
                      type="button"
                      className="icon-btn"
                      aria-label={`Delete ${expense.description}`}
                      title="Delete expense"
                      onClick={() =>
                        undoableDelete({
                          key: pendingKey('expense', expense.id),
                          label: expense.description,
                          commit: () => deleteExpense.mutate(expense.id),
                        })
                      }
                    >
                      <Icon name="x" size={15} />
                    </button>
                  </div>
                </li>
              )
            })}
          </ul>
        )}
      </section>

      <AddPanel label="Add expense">{(close) => <ExpenseForm trip={trip} onClose={close} />}</AddPanel>
    </div>
  )
}
