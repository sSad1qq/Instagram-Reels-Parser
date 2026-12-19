import { useState } from 'react'
import { defaults, type Filters } from './data'
import { Modal } from './common'

export function FilterForm({
  filters,
  names,
  apply,
  close,
}: {
  filters: Filters
  names: string[]
  apply: (f: Filters) => void
  close: () => void
}) {
  const [draft, set] = useState(filters)
  function input(key: Exclude<keyof Filters, 'repeated'>, label: string, type: string) {
    return (
      <label>
        {label}
        <input
          type={type}
          min={type === 'number' ? 0 : undefined}
          value={draft[key]}
          placeholder={type === 'number' ? 'Любое' : undefined}
          onChange={(e) => set({ ...draft, [key]: e.target.value })}
        />
      </label>
    )
  }
  function select(
    key: 'author' | 'video' | 'speech' | 'decision',
    label: string,
    options: Record<string, string>,
  ) {
    return (
      <label>
        {label}
        <select value={draft[key]} onChange={(e) => set({ ...draft, [key]: e.target.value })}>
          <option value="">Все</option>
          {Object.entries(options).map(([v, n]) => (
            <option key={v} value={v}>
              {n}
            </option>
          ))}
        </select>
      </label>
    )
  }
  const incorrect = !!(
    (draft.from && draft.to && draft.from > draft.to) ||
    (draft.viewMin && draft.viewMax && +draft.viewMin > +draft.viewMax)
  )
  return (
    <Modal title="Фильтры" close={close}>
      <form
        className="filters"
        onSubmit={(e) => {
          e.preventDefault()
          if (!incorrect) apply(draft)
        }}
      >
        {select('author', 'Автор или соавтор', Object.fromEntries(names.map((a) => [a, '@' + a])))}
        {select('video', 'Запись', { video: 'С видео', audio: 'Со звуком', none: 'Без видео' })}
        {input('from', 'Собрано с', 'date')}
        {input('to', 'По', 'date')}
        {input('viewMin', 'Просмотры от', 'number')}
        {input('viewMax', 'Просмотры до', 'number')}
        {input('likeMin', 'Лайки от', 'number')}
        {select('speech', 'Расшифровка', { speech: 'Есть текст', none: 'Без текста' })}
        {select('decision', 'Решение ИИ', {
          подходит: 'Подходит',
          мимо: 'Мимо',
          'на проверку': 'На проверку',
          none: 'Нет решения',
        })}
        <label className="check">
          <input
            type="checkbox"
            checked={draft.repeated}
            onChange={(e) => set({ ...draft, repeated: e.target.checked })}
          />
          Повторные показы
        </label>
        {incorrect && (
          <p className="col-span-2 text-red-300" role="alert">
            Начало диапазона больше конца.
          </p>
        )}
        <div className="col-span-2 flex items-center justify-between gap-4 pt-3">
          <button type="button" className="subtle" onClick={() => set(defaults)}>
            Очистить
          </button>
          <button className="primary" disabled={incorrect}>
            Применить
          </button>
        </div>
      </form>
    </Modal>
  )
}
