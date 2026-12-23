import { CheckCircle2, FileKey2, Save, Trash2, Upload } from 'lucide-react';
import { useRef, useState } from 'react';

interface CookiesStatus {
  configured: boolean;
  lineCount: number;
  updatedAt?: string;
}

interface CookiesSettingsCardProps {
  title: string;
  description: string;
  status: CookiesStatus;
  showUpdatedAt?: boolean;
  savedFileLabel: (fileName: string, lineCount: number) => string;
  savedTextLabel: (lineCount: number) => string;
  deletedText: string;
  uploadErrorText: string;
  saveErrorText: string;
  deleteErrorText: string;
  onSave: (content: string) => Promise<CookiesStatus>;
  onDelete: () => Promise<CookiesStatus>;
}

export function CookiesSettingsCard({
  title,
  description,
  status,
  showUpdatedAt = false,
  savedFileLabel,
  savedTextLabel,
  deletedText,
  uploadErrorText,
  saveErrorText,
  deleteErrorText,
  onSave,
  onDelete,
}: CookiesSettingsCardProps) {
  const [input, setInput] = useState('');
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<{ type: 'ok' | 'err'; text: string } | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const handleFileChange = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;
    setSaving(true);
    setMessage(null);
    try {
      const text = await file.text();
      const saved = await onSave(text);
      setInput('');
      setMessage({ type: 'ok', text: savedFileLabel(file.name, saved.lineCount) });
    } catch (err) {
      setMessage({ type: 'err', text: err instanceof Error ? err.message : uploadErrorText });
    } finally {
      setSaving(false);
    }
  };

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!input.trim()) return;
    setSaving(true);
    setMessage(null);
    try {
      const saved = await onSave(input);
      setInput('');
      setMessage({ type: 'ok', text: savedTextLabel(saved.lineCount) });
    } catch (err) {
      setMessage({ type: 'err', text: err instanceof Error ? err.message : saveErrorText });
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async () => {
    setSaving(true);
    setMessage(null);
    try {
      await onDelete();
      setInput('');
      setMessage({ type: 'ok', text: deletedText });
    } catch (err) {
      setMessage({ type: 'err', text: err instanceof Error ? err.message : deleteErrorText });
    } finally {
      setSaving(false);
    }
  };

  return (
    <form
      onSubmit={(e) => void handleSave(e)}
      className="bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl p-6 space-y-4"
    >
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 pb-4 border-b border-slate-200 dark:border-white/10">
        <div>
          <h2 className="text-base font-semibold text-slate-900 dark:text-slate-100 flex items-center gap-2">
            <FileKey2 className="w-4 h-4 text-sky-600 dark:text-sky-400" />
            {title}
          </h2>
          <p className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">{description}</p>
        </div>
        {status.configured && (
          <span className="inline-flex items-center gap-1.5 text-xs font-medium text-emerald-600 dark:text-emerald-400 whitespace-nowrap">
            <CheckCircle2 className="w-4 h-4" />
            Активны ({status.lineCount} строк)
          </span>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <input
          ref={fileInputRef}
          type="file"
          accept=".txt,text/plain"
          onChange={(e) => void handleFileChange(e)}
          className="hidden"
        />
        <button
          type="button"
          disabled={saving}
          onClick={() => fileInputRef.current?.click()}
          className="inline-flex items-center gap-2 px-3.5 py-2 rounded-lg text-xs font-medium bg-slate-100 dark:bg-[#0B0E14] hover:bg-slate-200 dark:hover:bg-white/5 border border-slate-200 dark:border-white/10 disabled:opacity-50 text-slate-800 dark:text-slate-200 transition-colors"
        >
          <Upload className="w-3.5 h-3.5" />
          Выбрать файл cookies.txt
        </button>
        {showUpdatedAt && status.updatedAt && (
          <span className="text-[11px] text-slate-500 dark:text-slate-400">
            Обновлены: {new Date(status.updatedAt).toLocaleString('ru-RU')}
          </span>
        )}
      </div>

      <textarea
        rows={3}
        value={input}
        onChange={(e) => setInput(e.target.value)}
        placeholder="# Netscape HTTP Cookie File..."
        className="w-full p-3 text-xs bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:outline-none focus:border-sky-500 font-mono"
      />

      {message && (
        <div
          className={`text-xs px-3.5 py-2.5 rounded-lg border ${
            message.type === 'ok'
              ? 'bg-emerald-50 dark:bg-emerald-500/10 border-emerald-200 dark:border-emerald-500/30 text-emerald-800 dark:text-emerald-300'
              : 'bg-red-50 dark:bg-red-500/10 border-red-200 dark:border-red-500/30 text-red-700 dark:text-red-300'
          }`}
        >
          {message.text}
        </div>
      )}

      <div className="flex flex-wrap justify-end gap-2">
        {status.configured && (
          <button
            type="button"
            disabled={saving}
            onClick={() => void handleDelete()}
            className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-xs font-medium bg-slate-100 dark:bg-[#0B0E14] hover:bg-red-50 dark:hover:bg-red-500/10 border border-slate-200 dark:border-white/10 text-slate-700 dark:text-slate-300 hover:text-red-600 dark:hover:text-red-400 transition-colors"
          >
            <Trash2 className="w-3.5 h-3.5" />
            Удалить cookies
          </button>
        )}
        <button
          type="submit"
          disabled={saving || !input.trim()}
          className="inline-flex items-center gap-2 px-4 py-2 rounded-lg text-xs font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-50 text-white transition-colors"
        >
          <Save className="w-3.5 h-3.5" />
          Сохранить cookies
        </button>
      </div>
    </form>
  );
}
