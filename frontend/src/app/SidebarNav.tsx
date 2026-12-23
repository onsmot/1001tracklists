import { History, ListMusic, Moon, Radio, Settings, Sun, X } from 'lucide-react';
import type { AppSettings, TelegramConfigStatus } from '../../../contracts/types.ts';

export type NavTab = 'releases' | 'jobs' | 'history' | 'settings';
export type ThemeMode = 'dark' | 'light';

export const NAV_ITEMS: Array<{ id: NavTab; label: string; icon: typeof Radio }> = [
  { id: 'releases', label: 'Новые релизы', icon: Radio },
  { id: 'jobs', label: 'Очередь и загрузка', icon: ListMusic },
  { id: 'history', label: 'История канала', icon: History },
  { id: 'settings', label: 'Настройки', icon: Settings },
];

export const TAB_TITLES: Record<NavTab, string> = {
  releases: 'Новые релизы',
  jobs: 'Очередь и загрузка',
  history: 'История канала',
  settings: 'Настройки',
};

function ThemeSwitcher({ theme, onChange }: { theme: ThemeMode; onChange: (next: ThemeMode) => void }) {
  return (
    <div
      role="group"
      aria-label="Выбор темы интерфейса"
      className="grid grid-cols-2 gap-1 p-1 bg-slate-100 dark:bg-[#0B0E14] border border-slate-200 dark:border-white/10 rounded-lg"
    >
      <button
        type="button"
        onClick={() => onChange('light')}
        aria-pressed={theme === 'light'}
        className={`flex items-center justify-center gap-1.5 py-1.5 px-2 rounded-md text-xs font-medium transition-colors whitespace-nowrap ${
          theme === 'light'
            ? 'bg-white text-slate-900 shadow-xs'
            : 'text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
        }`}
      >
        <Sun className="w-3.5 h-3.5 shrink-0" />
        Светлая
      </button>
      <button
        type="button"
        onClick={() => onChange('dark')}
        aria-pressed={theme === 'dark'}
        className={`flex items-center justify-center gap-1.5 py-1.5 px-2 rounded-md text-xs font-medium transition-colors whitespace-nowrap ${
          theme === 'dark'
            ? 'bg-[#1A2130] text-slate-100'
            : 'text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-200'
        }`}
      >
        <Moon className="w-3.5 h-3.5 shrink-0" />
        Тёмная
      </button>
    </div>
  );
}

interface SidebarNavProps {
  activeTab: NavTab;
  onSelectTab: (tab: NavTab) => void;
  activeJobsCount: number;
  historyCount: number;
  telegramConfig: TelegramConfigStatus;
  settings: AppSettings;
  theme: ThemeMode;
  onThemeChange: (next: ThemeMode) => void;
  mobileMenuOpen: boolean;
  onCloseMobileMenu: () => void;
}

export function SidebarNav({
  activeTab,
  onSelectTab,
  activeJobsCount,
  historyCount,
  telegramConfig,
  settings,
  theme,
  onThemeChange,
  mobileMenuOpen,
  onCloseMobileMenu,
}: SidebarNavProps) {
  return (
    <>
      {/* Desktop Sidebar */}
      <aside className="hidden lg:flex lg:flex-col w-64 shrink-0 border-r border-slate-200 dark:border-white/10 bg-white dark:bg-[#0F131C]">
        <div className="h-16 px-6 flex items-center border-b border-slate-200 dark:border-white/10">
          <a
            href="/"
            onClick={(e) => {
              e.preventDefault();
              onSelectTab('releases');
            }}
            className="text-xl font-bold tracking-tight text-slate-900 dark:text-white whitespace-nowrap shrink-0 font-display"
          >
            SetCast
          </a>
        </div>

        <nav className="flex-1 p-3 space-y-1">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const isActive = activeTab === item.id;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => onSelectTab(item.id)}
                className={`w-full flex items-center justify-between px-3 py-2.5 rounded-lg text-sm font-medium transition-colors whitespace-nowrap ${
                  isActive
                    ? 'bg-sky-50 dark:bg-sky-500/15 text-sky-700 dark:text-sky-300'
                    : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-100 hover:bg-slate-100 dark:hover:bg-white/5'
                }`}
              >
                <span className="flex items-center gap-2.5">
                  <Icon className="w-4 h-4 shrink-0" />
                  {item.label}
                </span>
                {item.id === 'jobs' && activeJobsCount > 0 && (
                  <span className="font-mono tabular-nums text-xs text-sky-600 dark:text-sky-400">
                    {activeJobsCount}
                  </span>
                )}
              </button>
            );
          })}
        </nav>

        <div className="p-4 border-t border-slate-200 dark:border-white/10 space-y-3 text-xs">
          <div className="space-y-2">
            <div className="flex items-center justify-between text-slate-500 dark:text-slate-400">
              <span>Telegram-бот</span>
              <span
                className={
                  telegramConfig.connectionError
                    ? 'text-red-600 dark:text-red-400'
                    : telegramConfig.configured
                      ? 'text-emerald-600 dark:text-emerald-400'
                      : 'text-amber-600 dark:text-amber-400'
                }
                title={telegramConfig.connectionError || telegramConfig.channelTitle || ''}
              >
                {telegramConfig.connectionError
                  ? 'Ошибка канала'
                  : telegramConfig.botUsername
                    ? `@${telegramConfig.botUsername}`
                    : telegramConfig.configured
                      ? 'Настроен'
                      : 'Не задан'}
              </span>
            </div>
            <div className="flex items-center justify-between text-slate-500 dark:text-slate-400">
              <span>Автомониторинг</span>
              <span className={settings.autoPollEnabled ? 'text-sky-600 dark:text-sky-400' : 'text-slate-400 dark:text-slate-500'}>
                {settings.autoPollEnabled ? `Раз в ${settings.autoPollIntervalMinutes} мин` : 'Выключен'}
              </span>
            </div>
            <div className="flex items-center justify-between text-slate-500 dark:text-slate-400">
              <span>Опубликовано</span>
              <span className="font-mono tabular-nums text-slate-900 dark:text-slate-200">{historyCount}</span>
            </div>
          </div>

          <div className="pt-3 border-t border-slate-200 dark:border-white/10">
            <ThemeSwitcher theme={theme} onChange={onThemeChange} />
          </div>
        </div>
      </aside>

      {/* Mobile Drawer */}
      {mobileMenuOpen && (
        <div className="fixed inset-0 z-50 lg:hidden flex">
          <div className="fixed inset-0 bg-black/40 dark:bg-black/70" onClick={onCloseMobileMenu} />
          <aside className="relative w-64 max-w-[80vw] bg-white dark:bg-[#0F131C] border-r border-slate-200 dark:border-white/10 flex flex-col z-10">
            <div className="h-16 px-5 flex items-center justify-between border-b border-slate-200 dark:border-white/10">
              <span className="text-xl font-bold tracking-tight text-slate-900 dark:text-white font-display">
                SetCast
              </span>
              <button
                type="button"
                onClick={onCloseMobileMenu}
                className="p-1.5 text-slate-500 dark:text-slate-400 hover:text-slate-900 dark:hover:text-white"
              >
                <X className="w-5 h-5" />
              </button>
            </div>
            <nav className="flex-1 p-3 space-y-1">
              {NAV_ITEMS.map((item) => {
                const Icon = item.icon;
                const isActive = activeTab === item.id;
                return (
                  <button
                    key={item.id}
                    type="button"
                    onClick={() => {
                      onSelectTab(item.id);
                      onCloseMobileMenu();
                    }}
                    className={`w-full flex items-center gap-2.5 px-3 py-2.5 rounded-lg text-sm font-medium ${
                      isActive
                        ? 'bg-sky-50 dark:bg-sky-500/15 text-sky-700 dark:text-sky-300'
                        : 'text-slate-600 dark:text-slate-400 hover:text-slate-900 dark:hover:text-slate-100'
                    }`}
                  >
                    <Icon className="w-4 h-4" />
                    {item.label}
                  </button>
                );
              })}
            </nav>
            <div className="p-4 border-t border-slate-200 dark:border-white/10">
              <ThemeSwitcher theme={theme} onChange={onThemeChange} />
            </div>
          </aside>
        </div>
      )}
    </>
  );
}
