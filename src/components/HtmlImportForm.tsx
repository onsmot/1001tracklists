import { Loader2 } from 'lucide-react';
import { useState } from 'react';

interface HtmlImportFormProps {
  onImport: (html: string) => Promise<void>;
  submitLabel?: string;
  submittingLabel?: string;
  placeholder?: string;
  rows?: number;
  onCancel?: () => void;
  cancelLabel?: string;
  externalError?: string | null;
}

/**
 * Reusable HTML paste/submit block.
 * Intentionally rendered as a <div> (not <form>) so it can safely sit inside
 * parent modal forms such as EditPublishedPostModal without nested-form bugs.
 */
export function HtmlImportForm({
  onImport,
  submitLabel = 'Загрузить треклист из HTML',
  submittingLabel = 'Разбор HTML...',
  placeholder = 'Вставьте сюда исходный HTML страницы с 1001tracklists.com...',
  rows = 5,
  onCancel,
  cancelLabel = 'Отмена',
  externalError,
}: HtmlImportFormProps) {
  const [htmlInput, setHtmlInput] = useState('');
  const [localError, setLocalError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const error = externalError ?? localError;

  const handleSubmit = async () => {
    const raw = htmlInput.trim();
    if (!raw) {
      setLocalError('Вставьте исходный HTML страницы треклиста.');
      return;
    }
    setSubmitting(true);
    setLocalError(null);
    try {
      await onImport(raw);
      setHtmlInput('');
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : 'Ошибка разбора HTML');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="space-y-2.5">
      <textarea
        value={htmlInput}
        onChange={(e) => {
          setHtmlInput(e.target.value);
          if (localError) setLocalError(null);
        }}
        rows={rows}
        placeholder={placeholder}
        className="w-full p-2.5 text-xs font-mono bg-slate-50 dark:bg-[#0b0f17] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500"
      />

      {error && (
        <div className="text-xs text-red-600 dark:text-red-400 bg-red-50 dark:bg-red-500/10 border border-red-200 dark:border-red-500/20 rounded-lg px-3 py-2">
          {error}
        </div>
      )}

      <div className="flex flex-wrap items-center justify-end gap-2">
        {onCancel && (
          <button
            type="button"
            onClick={onCancel}
            disabled={submitting}
            className="px-3.5 py-2 rounded-lg text-xs font-medium bg-slate-100 hover:bg-slate-200 dark:bg-white/5 dark:hover:bg-white/10 text-slate-700 dark:text-slate-200 transition-colors disabled:opacity-50"
          >
            {cancelLabel}
          </button>
        )}
        <button
          type="button"
          onClick={() => void handleSubmit()}
          disabled={submitting || !htmlInput.trim()}
          className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 text-white transition-colors disabled:opacity-40"
        >
          {submitting && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
          {submitting ? submittingLabel : submitLabel}
        </button>
      </div>
    </div>
  );
}
