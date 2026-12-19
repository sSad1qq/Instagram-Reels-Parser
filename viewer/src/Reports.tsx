import { useContext, useState } from 'react'
import { ArrowUpRight, CaretRight } from '@phosphor-icons/react'
import {
  authorUrl,
  byAuthor,
  compare,
  count,
  date,
  day,
  fields,
  names,
  number,
  ratingOf,
  ratings,
  totals,
  type Catalog,
  type Field,
  type Page,
} from './data'
import { Empty, Poster, RatingMark, Titles } from './common'
import { SortHead } from './Collection'

export function Authors({
  authors,
  search,
  open,
}: {
  authors: ReturnType<typeof byAuthor>
  search: string
  open: (name: string) => void
}) {
  type Sort = 'author' | 'count' | Field
  const [sort, set] = useState<Sort>('count')
  const [asc, direction] = useState(false)
  const value = (a: (typeof authors)[number]) =>
    sort === 'author' ? a.name.toLowerCase() : sort === 'count' ? a.reels.length : a.totals[sort].value
  const rows = authors
    .filter((a) => a.name.toLowerCase().includes(search.trim().toLowerCase().replace(/^@/, '')))
    .sort((a, b) => compare(value(a), value(b), asc) || a.name.localeCompare(b.name))
  const head = (key: Sort, title: string) => (
    <SortHead
      name={title}
      key={key}
      active={sort === key}
      asc={asc}
      change={() => {
        direction(sort === key ? !asc : key === 'author')
        set(key)
      }}
    />
  )
  if (!rows.length)
    return (
      <Empty
        title="Авторов не найдено"
        hint={search ? 'Проверьте написание имени.' : 'Имена появятся после сбора роликов с авторами.'}
      />
    )
  return (
    <>
      <p className="description">
        Суммы по последним доступным замерам. Совместный Reel учитывается у каждого соавтора.
      </p>
      <div className="table-box" role="region" aria-label="Статистика авторов" tabIndex={0}>
        <table className="authors">
          <thead>
            <tr>
              {head('author', 'Автор')}
              {head('count', 'Reels')}
              {fields.map((k) => head(k, names[k]))}
              <th>Профиль</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((a) => (
              <tr key={a.name}>
                <td>
                  <button className="author-row" onClick={() => open(a.name)}>
                    <span className="portrait">
                      <Poster reel={a.reels[0]} />
                    </span>
                    @{a.name}
                    <CaretRight />
                  </button>
                </td>
                <td>{a.reels.length}</td>
                {fields.map((k) => {
                  const stat = a.totals[k]
                  return (
                    <td
                      key={k}
                      className={stat.known ? '' : 'muted'}
                      title={'Известно для ' + stat.known + ' из ' + a.reels.length}
                    >
                      {stat.value === undefined ? '—' : number(stat.value, false, stat.rounded)}
                      {stat.known > 0 && stat.known < a.reels.length && (
                        <span className="block text-xs muted">
                          {stat.known} из {a.reels.length}
                        </span>
                      )}
                    </td>
                  )
                })}
                <td>
                  <a
                    className="external"
                    href={authorUrl(a.name)}
                    target="_blank"
                    rel="noreferrer"
                    aria-label={'Открыть профиль @' + a.name}
                  >
                    <ArrowUpRight />
                  </a>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  )
}

export function Analytics({
  data,
  visit,
  onDay,
}: {
  data: Catalog
  visit: (page: Page) => void
  onDay: (day: string) => void
}) {
  const title = useContext(Titles)
  const { items } = data
  const days = new Map<string, number>()
  for (const item of items) {
    const key = day(item.collected)
    days.set(key, (days.get(key) ?? 0) + 1)
  }
  const peak = Math.max(1, ...days.values())
  const shows = items.reduce((sum, r) => sum + r.shows, 0)
  const rated = items.filter((r) => r.rating).length
  const breakdown = ratings.map((k) => ({ k, n: items.filter((i) => ratingOf(i) === k).length }))
  const percent = (n: number) => (items.length ? (100 * n) / items.length : 0)
  return (
    <div className="reports">
      <dl className="summary">
        {Object.entries({
          'Уникальные Reels': items.length,
          'С видео': items.filter((r) => r.video).length,
          'Повторные показы': shows - items.length,
          Пропуски: data.skipped,
          'Сеансы сбора': data.sessions,
        }).map(([label, n]) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd>{count(n)}</dd>
          </div>
        ))}
      </dl>
      <section>
        <h2>Сбор по дням</h2>
        <p className="description">Новые публикации по дате первого показа</p>
        <div className="days">
          {[...days].map(([d, n]) => (
            <button key={d} onClick={() => onDay(d)}>
              <span>{date(d + 'T12:00:00')}</span>
              <span className="track">
                <span style={{ width: (100 * n) / peak + '%' }} />
              </span>
              <strong>{count(n)}</strong>
            </button>
          ))}
          {!days.size && <p className="muted">Пока нет публикаций</p>}
        </div>
      </section>
      <section>
        <h2>Мои оценки</h2>
        <p className="description">
          Оценено {rated} из {items.length}
        </p>
        <div className="distribution" aria-hidden="true">
          {breakdown.map(({ k, n }) => (
            <span key={k} className={'tone-' + k} style={{ width: percent(n) + '%' }} />
          ))}
        </div>
        {breakdown.map(({ k, n }) => (
          <button key={k} className="legend" onClick={() => visit(k)}>
            <RatingMark kind={k} />
            {title[k]}
            <span className="ml-auto muted">
              {percent(n).toLocaleString('ru-RU', { maximumFractionDigits: 1 })}%
            </span>
            <strong>{n}</strong>
            <CaretRight />
          </button>
        ))}
      </section>
      <section className="coverage">
        <h2>Статистика Reels</h2>
        <p className="description">
          Для каждого ролика берём последний известный замер. Скрытые счётчики в сумму не входят.
        </p>
        {fields.map((k) => {
          const stat = totals(items, k)
          return (
            <div className="coverage-row" key={k}>
              <div>{names[k]}</div>
              <div className="track">
                <span style={{ width: percent(stat.known) + '%' }} />
              </div>
              <div className="muted">
                {stat.known} из {items.length}
              </div>
              <strong>
                {stat.value === undefined ? '—' : number(stat.value, false, stat.rounded)}
              </strong>
            </div>
          )
        })}
      </section>
    </div>
  )
}
