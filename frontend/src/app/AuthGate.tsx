import { Lock } from 'lucide-react';
import { useState } from 'react';
import type { AuthStatus } from '../../../contracts/types.ts';
import { loginAdmin, setupAdminPassword } from '../shared/api/index.ts';

interface AuthGateProps {
  authStatus: AuthStatus | null;
  onAuthenticated: (nextStatus?: AuthStatus) => void;
}

export function AuthGate({ authStatus, onAuthenticated }: AuthGateProps) {
  const [password, setPassword] = useState('');
  const [passwordConfirm, setPasswordConfirm] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const isSetup = authStatus?.needsSetup === true;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    if (!password.trim()) return;
    if (isSetup) {
      if (password.length < 8) {
        setError('Пароль должен содержать минимум 8 символов.');
        return;
      }
      if (password !== passwordConfirm) {
        setError('Пароли не совпадают.');
        return;
      }
    }
    setSubmitting(true);
    try {
      if (isSetup) {
        await setupAdminPassword(password);
        onAuthenticated({ configured: true, needsSetup: false, mode: 'password' });
      } else {
        await loginAdmin(password);
        onAuthenticated();
      }
      setPassword('');
      setPasswordConfirm('');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Ошибка входа');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="min-h-screen bg-[#F8FAFC] dark:bg-[#0B0E14] text-slate-900 dark:text-slate-100 flex items-center justify-center p-4">
      <form
        onSubmit={(e) => void handleSubmit(e)}
        className="w-full max-w-sm bg-white dark:bg-[#121721] border border-slate-200 dark:border-white/10 rounded-xl p-6 space-y-5 shadow-lg"
      >
        <div className="flex items-center gap-3">
          <div className="w-10 h-10 rounded-lg bg-sky-500/15 text-sky-600 dark:text-sky-400 flex items-center justify-center shrink-0">
            <Lock className="w-5 h-5" />
          </div>
          <div>
            <h1 className="text-lg font-bold tracking-tight font-display">SetCast</h1>
            <p className="text-xs text-slate-500 dark:text-slate-400">
              {isSetup ? 'Создайте пароль администратора (один раз)' : 'Вход в панель управления VPS'}
            </p>
          </div>
        </div>

        <div className="space-y-3">
          <div>
            <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1.5">
              {isSetup ? 'Новый пароль (мин. 8 символов)' : 'Пароль администратора'}
            </label>
            <input
              type="password"
              autoFocus
              required
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder={isSetup ? 'Введите надёжный пароль' : 'ADMIN_SECRET или пароль'}
              className="w-full h-10 px-3 text-sm bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 focus:outline-none focus:border-sky-500"
            />
          </div>

          {isSetup && (
            <div>
              <label className="block text-xs font-medium text-slate-700 dark:text-slate-300 mb-1.5">
                Подтвердите пароль
              </label>
              <input
                type="password"
                required
                value={passwordConfirm}
                onChange={(e) => setPasswordConfirm(e.target.value)}
                placeholder="Повторите пароль"
                className="w-full h-10 px-3 text-sm bg-slate-50 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg text-slate-900 dark:text-slate-100 focus:outline-none focus:border-sky-500"
              />
            </div>
          )}
        </div>

        {error && (
          <div className="text-xs px-3 py-2 rounded-lg bg-red-50 dark:bg-red-500/10 border border-red-200 dark:border-red-500/30 text-red-700 dark:text-red-300">
            {error}
          </div>
        )}

        <button
          type="submit"
          disabled={submitting || !authStatus}
          className="w-full h-10 rounded-lg text-sm font-medium bg-sky-500 hover:bg-sky-400 disabled:opacity-50 text-white transition-colors"
        >
          {submitting ? 'Проверка...' : isSetup ? 'Сохранить и войти' : 'Войти'}
        </button>
      </form>
    </div>
  );
}
