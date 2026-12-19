import { useEffect, useMemo, useRef, useState } from 'react'
import {
  ArrowsClockwise,
  ChartBar,
  Database,
  FilmStrip,
  GridFour,
  Keyboard,
  List,
  MagnifyingGlass,
  Rows,
  SlidersHorizontal,
  SortAscending,
  SortDescending,
  Stack,
  UsersThree,
  X,
} from '@phosphor-icons/react'
import {
  byAuthor,
  defaults,
  labels,
  ratingOf,
  ratings,
  selected,
  sortLabels,
  useCatalog,
  type Filters,
  type Page,
  type Reel,
  type Sorting,
  type View,
} from './data'
import { Empty, Modal, RatingMark, Titles } from './common'
import { FilterForm } from './Filters'
import { Gallery, ReelTable } from './Collection'
import { Authors, Analytics } from './Reports'
import { Player } from './Player'

const mainPages = { all: FilmStrip, authors: UsersThree, stats: ChartBar }
const views = [
  ['grid', 'Галерея', GridFour],
  ['table', 'Таблица', Rows],
  ['feed', 'Лента', Stack],
] as const
const batch = 40
function Help({ close }: { close: () => void }) {
  return (
    <Modal title="Управление" close={close}>
      <div className="help">
        {[
          ['/', 'Поиск'],
          ['↑  ↓', 'Предыдущий и следующий Reel'],
          ['Пробел', 'Воспроизведение и пауза'],
          ['M', 'Звук'],
          ['Esc', 'Закрыть окно'],
        ].map(([key, text]) => (
          <div key={key}>
            <span>{text}</span>
            <kbd>{key}</kbd>
          </div>
        ))}
        <p className="description">
          В ленте прокручивайте видео колёсиком или свайпом. В галерее наведите курсор для просмотра без
          звука.
        </p>
        <p className="description">
          Плеер показывает сохранённый фрагмент. Полный Reel открывается в Instagram. Каталог
          обновляется каждые 15 секунд и работает только на чтение.
        </p>
      </div>
    </Modal>
  )
}

export default function App() {
  const { data, error, refresh, busy, updated } = useCatalog()
  const [page, setPage] = useState<Page>('all')
  const [view, setView] = useState<Exclude<View, 'feed'>>('grid')
  const [feed, setFeed] = useState(false)
  const [sort, setSort] = useState<Sorting>('collected')
  const [asc, direction] = useState(false)
  const [filters, setFilters] = useState<Filters>(defaults)
  const [limit, setLimit] = useState(batch)
  const [query, search] = useState('')
  const [popup, show] = useState<'filters' | 'help' | 'nav' | null>(null)
  const [current, focus] = useState<string | null>(null)
  const searchBox = useRef<HTMLInputElement>(null)
  const title = labels(data)
  const authors = useMemo(() => byAuthor(data?.items ?? []), [data])
  const list = useMemo(
    () => selected(data?.items ?? [], page, query, filters, sort, asc),
    [data, page, query, filters, sort, asc],
  )
  const items = list.slice(0, limit)
  const catalog = page !== 'authors' && page !== 'stats'
  const active = Object.values(filters).filter(Boolean).length
  const filtered = active > 0 || query.trim() !== ''
  const total =
    page === 'all'
      ? data?.items.length
      : page === 'authors'
        ? authors.length
        : data?.items.filter((r) => ratingOf(r) === page).length
  const count =
    page === 'authors'
      ? authors.filter((a) =>
          a.name.toLowerCase().includes(query.trim().toLowerCase().replace(/^@/, '')),
        ).length
      : filtered
        ? list.length
        : total
  const close = () => show(null)
  const reset = () => {
    setFilters(defaults)
    search('')
    setLimit(batch)
  }
  function visit(next: Page) {
    if (!catalog || next === 'authors' || next === 'stats' || next === page) reset()
    setPage(next)
    setLimit(batch)
    close()
    focus(null)
    window.scrollTo(0, 0)
  }
  function filterBy(f: Partial<Filters>) {
    visit('all')
    search('')
    setFilters({ ...defaults, ...f })
  }
  const author = (name: string) => filterBy({ author: name })
  function changeSort(next: Sorting) {
    direction(next === sort ? !asc : next === 'author')
    setSort(next)
  }
  const open = (r: Reel) => focus(r.code)
  const closePlayer = () => {
    focus(null)
    setFeed(false)
  }
  function selectView(v: View) {
    if (v === 'feed') {
      if (list.length) {
        setFeed(true)
        open(list[0])
      }
    } else setView(v)
  }
  useEffect(() => {
    function keys(e: KeyboardEvent) {
      if (
        e.key === '/' &&
        !e.metaKey &&
        !e.ctrlKey &&
        !document.querySelector('dialog[open]') &&
        e.target !== searchBox.current
      ) {
        e.preventDefault()
        searchBox.current?.focus()
      }
    }
    window.addEventListener('keydown', keys)
    return () => window.removeEventListener('keydown', keys)
  }, [])
  useEffect(() => {
    if (data && !list.length && current) closePlayer()
  }, [data, list.length, current])
  const side = (
    <>
      <div className="brand">
        <img src="/mark.svg" alt="" width="34" height="34" />
        Reels<span>DB</span>
      </div>
      <nav aria-label="Каталог">
        {(Object.keys(mainPages) as (keyof typeof mainPages)[]).map((k) => {
          const Icon = mainPages[k]
          return (
            <button key={k} aria-current={page === k ? 'page' : undefined} onClick={() => visit(k)}>
              <Icon />
              {title[k]}
              {k === 'all' && <small>{data?.items.length}</small>}
            </button>
          )
        })}
        <h3>Оценки</h3>
        {ratings.map((k) => (
          <button key={k} aria-current={page === k ? 'page' : undefined} onClick={() => visit(k)}>
            <RatingMark kind={k} />
            {title[k]}
            <small>{data?.items.filter((r) => ratingOf(r) === k).length}</small>
          </button>
        ))}
      </nav>
      <div className="mt-auto">
        <button className="shortcuts" onClick={() => show('help')}>
          <Keyboard />
          Управление
        </button>
        <div className="database">
          <Database size={22} />
          <div>
            <strong>{data?.trial ?? 'Основная база'}</strong>
            <span>
              <i className={error ? 'offline' : ''} />
              {error ? 'Нет связи' : 'Только чтение'}
            </span>
          </div>
        </div>
      </div>
    </>
  )
  return (
    <Titles.Provider value={title}>
      <aside className="sidebar">{side}</aside>
      {popup === 'nav' && (
        <Modal title="Навигация" close={close} variant="drawer">
          <div className="sidebar mobile">{side}</div>
        </Modal>
      )}
      <main>
        <div className="content">
          <header className="top">
            <button className="icon-btn menu" aria-label="Меню" onClick={() => show('nav')}>
              <List />
            </button>
            <h1>
              {title[page]}
              {page !== 'stats' && data && <span>{count}</span>}
            </h1>
            {page !== 'stats' && (
              <div className="searchbox">
                <MagnifyingGlass size={19} />
                <input
                  ref={searchBox}
                  aria-label="Поиск"
                  placeholder={catalog ? 'Поиск по автору или описанию' : 'Найти автора'}
                  value={query}
                  onChange={(e) => {
                    search(e.target.value)
                    setLimit(batch)
                  }}
                  onKeyDown={(e) => {
                    if (e.key === 'Escape') {
                      search('')
                      e.currentTarget.blur()
                    }
                  }}
                />
                {query ? (
                  <button aria-label="Очистить поиск" onClick={() => search('')}>
                    <X />
                  </button>
                ) : (
                  <kbd>/</kbd>
                )}
              </div>
            )}
            <button
              className="icon-btn border-btn refresh"
              aria-label="Обновить"
              title={updated ? 'Обновлено в ' + updated.toLocaleTimeString('ru-RU') : 'Обновить'}
              onClick={refresh}
              disabled={busy}
            >
              <ArrowsClockwise className={busy ? 'animate-spin' : ''} size={20} />
            </button>
          </header>
          {error && (
            <div className="error" role="alert">
              Каталог недоступен. Проверьте, запущен ли сервер.
              {data && ' Показаны последние полученные данные.'}
              <button onClick={refresh}>Повторить</button>
            </div>
          )}
          {catalog && (
            <>
              <div className="tools">
                <div className="switch" role="group" aria-label="Режим просмотра">
                  {views.map(([key, label, Icon]) => (
                    <button
                      key={key}
                      title={label}
                      aria-label={label}
                      aria-pressed={view === key}
                      onClick={() => selectView(key)}
                      disabled={key === 'feed' && !list.length}
                    >
                      <Icon weight={view === key ? 'fill' : 'regular'} />
                      <span>{label}</span>
                    </button>
                  ))}
                </div>
                <div className="sort">
                  <button
                    onClick={() => direction(!asc)}
                    title={asc ? 'По возрастанию' : 'По убыванию'}
                    aria-label="Изменить порядок"
                  >
                    {asc ? <SortAscending /> : <SortDescending />}
                  </button>
                  <select
                    aria-label="Сортировка"
                    value={sort}
                    onChange={(e) => changeSort(e.target.value as Sorting)}
                  >
                    {Object.entries(sortLabels).map(([v, n]) => (
                      <option key={v} value={v}>
                        {v === 'collected' ? (asc ? 'Сначала старые' : 'Сначала новые') : n}
                      </option>
                    ))}
                  </select>
                </div>
                <button
                  className={'filter-btn ' + (active ? 'on' : '')}
                  aria-label="Фильтры"
                  onClick={() => show('filters')}
                >
                  <SlidersHorizontal />
                  <span>Фильтры</span>
                  {active > 0 && <b>{active}</b>}
                </button>
              </div>
              {active > 0 && (
                <div className="chips">
                  {filters.author && <span>@{filters.author}</span>}
                  {(filters.from || filters.to) && (
                    <span>
                      Сбор {filters.from && 'с ' + filters.from} {filters.to && 'по ' + filters.to}
                    </span>
                  )}
                  {filters.viewMin && <span>Просмотры от {filters.viewMin}</span>}
                  {filters.viewMax && <span>Просмотры до {filters.viewMax}</span>}
                  {filters.likeMin && <span>Лайки от {filters.likeMin}</span>}
                  {filters.video && (
                    <span>
                      {filters.video === 'video'
                        ? 'С видео'
                        : filters.video === 'audio'
                          ? 'Со звуком'
                          : 'Без видео'}
                    </span>
                  )}
                  {filters.speech && (
                    <span>{filters.speech === 'speech' ? 'С расшифровкой' : 'Без расшифровки'}</span>
                  )}
                  {filters.decision && (
                    <span>ИИ · {filters.decision === 'none' ? 'нет решения' : filters.decision}</span>
                  )}
                  {filters.repeated && <span>Повторные показы</span>}
                  <button className="subtle" onClick={reset}>
                    <X />
                    Сбросить
                  </button>
                </div>
              )}
            </>
          )}
          {!data && !error && (
            <div className="gallery" aria-label="Загрузка каталога">
              {Array.from({ length: 10 }, (_, i) => (
                <div className="skeleton" key={i} />
              ))}
            </div>
          )}
          {data &&
            (page === 'authors' ? (
              <Authors authors={authors} open={author} search={query} />
            ) : page === 'stats' ? (
              <Analytics data={data} visit={visit} onDay={(d) => filterBy({ from: d, to: d })} />
            ) : !list.length ? (
              <Empty
                title={filtered ? 'Ничего не найдено' : 'Здесь пока нет роликов'}
                hint={
                  filtered
                    ? 'Попробуйте другой запрос или измените фильтры.'
                    : page === 'all'
                      ? 'После первого сбора публикации появятся здесь.'
                      : 'В этой категории пока нет публикаций.'
                }
                action={
                  filtered ? (
                    <button className="primary" onClick={reset}>
                      Сбросить фильтры
                    </button>
                  ) : (
                    page !== 'all' && (
                      <button className="primary" onClick={() => visit('all')}>
                        Все Reels
                      </button>
                    )
                  )
                }
              />
            ) : (
              <>
                {view === 'table' ? (
                  <ReelTable
                    items={items}
                    open={open}
                    author={author}
                    sort={sort}
                    asc={asc}
                    change={changeSort}
                  />
                ) : (
                  <Gallery items={items} open={open} author={author} />
                )}
                {limit < list.length && (
                  <button className="more" onClick={() => setLimit(limit + batch)}>
                    Показать ещё · {list.length - limit}
                  </button>
                )}
              </>
            ))}
        </div>
      </main>
      {popup === 'help' && <Help close={close} />}
      {popup === 'filters' && (
        <FilterForm
          filters={filters}
          names={authors.map((a) => a.name).sort()}
          apply={(f) => {
            setFilters(f)
            setLimit(batch)
            close()
          }}
          close={close}
        />
      )}
      {current && list.length > 0 && (
        <Player
          items={list}
          code={current}
          feed={feed}
          move={focus}
          close={closePlayer}
          revision={updated}
        />
      )}
    </Titles.Provider>
  )
}
