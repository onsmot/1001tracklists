export type AntiBotKind =
  | 'overuse'
  | 'managed_challenge'
  | 'turnstile'
  | 'js_forward'
  | 'rate_limit'
  | 'forbidden'
  | 'partial_206'
  | 'camoufox_error'
  | 'cooldown';

export interface AntiBotInfo {
  kind: AntiBotKind;
  title: string;
  hint: string;
  detail: string;
  cooldownMinutes?: number;
}

const ANTI_BOT_KEYWORDS =
  /(limited due to overuse|overuse|turnstile|managed challenge|js forward|http\s*(?:206|403|429)|too many requests|camoufox|антибот|на паузе|временно ограничил)/i;

function extractDetail(raw: string): string {
  const afterPause = raw.match(/после:\s*(.+?)\.?$/i);
  if (afterPause?.[1]) {
    return afterPause[1].trim();
  }
  const start = raw.indexOf('(');
  const end = raw.lastIndexOf(')');
  if (start !== -1 && end > start) {
    const inside = raw.slice(start + 1, end).trim();
    if (inside && ANTI_BOT_KEYWORDS.test(inside)) {
      return inside;
    }
  }
  return raw;
}

function extractHttpStatus(text: string): string | null {
  const match = text.match(/http\s*(\d{3})/i);
  return match?.[1] ?? null;
}

export function parseAntiBotError(rawError?: string | null): AntiBotInfo | null {
  const raw = (rawError || '').trim();
  if (!raw || !ANTI_BOT_KEYWORDS.test(raw)) {
    return null;
  }

  const pauseMatch = raw.match(/пауз[ае]\s*~?\s*(\d+)\s*мин/i);
  const cooldownMinutes = pauseMatch ? Number.parseInt(pauseMatch[1], 10) : undefined;
  const detail = extractDetail(raw);
  const focus = detail.includes('→') ? detail.split('→').pop()!.trim() : detail;
  const focusLow = focus.toLowerCase();
  const status = extractHttpStatus(focus);

  if (focusLow.includes('overuse')) {
    return {
      kind: 'overuse',
      title: `Лимит IP (${status ? `${status} ` : ''}overuse)`,
      hint: 'Текущий IP временно ограничен 1001Tracklists. Смените IP прокси или дождитесь окончания паузы.',
      detail,
      cooldownMinutes,
    };
  }

  if (focusLow.includes('camoufox error')) {
    return {
      kind: 'camoufox_error',
      title: 'Сбой браузера Camoufox',
      hint: 'Не удалось запустить резервный браузер для обхода проверки. Проверьте логи VPS или вставьте HTML вручную.',
      detail,
      cooldownMinutes,
    };
  }

  if (focusLow.includes('managed challenge')) {
    return {
      kind: 'managed_challenge',
      title: status ? `Cloudflare Managed Challenge (${status})` : 'Cloudflare Managed Challenge',
      hint: 'Полноэкранная проверка Cloudflare. Попробуйте другой IP или вставьте HTML вручную.',
      detail,
      cooldownMinutes,
    };
  }

  if (focusLow.includes('turnstile')) {
    return {
      kind: 'turnstile',
      title: status ? `Cloudflare Turnstile (${status})` : 'Cloudflare Turnstile',
      hint: 'Требуется JS-проверка (чекбокс). Проверьте логи Camoufox или вставьте HTML вручную.',
      detail,
      cooldownMinutes,
    };
  }

  if (focusLow.includes('js forward')) {
    return {
      kind: 'js_forward',
      title: status ? `JS-проверка (${status})` : 'JS-проверка переадресации',
      hint: '1001Tracklists запросил JS-редирект. Повторите позже или вставьте HTML вручную.',
      detail,
      cooldownMinutes,
    };
  }

  if (status === '429' || focusLow.includes('too many requests')) {
    return {
      kind: 'rate_limit',
      title: 'Слишком много запросов (429)',
      hint: 'Сработало ограничение частоты запросов, очередь поставлена на паузу.',
      detail,
      cooldownMinutes,
    };
  }

  if (status === '403' || focusLow.includes('forbidden')) {
    return {
      kind: 'forbidden',
      title: 'Доступ запрещён (HTTP 403)',
      hint: '1001Tracklists отклонил запрос с этого IP. Проверьте прокси или вставьте HTML вручную.',
      detail,
      cooldownMinutes,
    };
  }

  if (status === '206' || focusLow.includes('partial')) {
    return {
      kind: 'partial_206',
      title: 'Неполный ответ / антибот (HTTP 206)',
      hint: 'Сервер вернул урезанную страницу вместо треклиста. Проверьте логи Camoufox или вставьте HTML вручную.',
      detail,
      cooldownMinutes,
    };
  }

  return {
    kind: 'cooldown',
    title: 'Пауза из-за антибота',
    hint: 'Парсер ждёт окончания паузы перед следующей попыткой; при необходимости вставьте HTML вручную.',
    detail,
    cooldownMinutes,
  };
}
