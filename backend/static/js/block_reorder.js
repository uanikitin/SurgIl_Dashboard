/**
 * Drag-and-drop модуль для переупорядочивания блоков отчёта.
 *
 * Использование:
 *   BlockReorder.init('#wz3-attached-list', {
 *     apiEndpoint: '/api/customer-daily/blocks/reorder',
 *     onReorder: (ids) => console.log('Новый порядок:', ids),
 *   });
 *
 * Требования к карточкам:
 *   - Каждая карточка должна иметь data-block-id="123"
 *   - Карточки находятся внутри контейнера
 */

(function () {
  'use strict';

  const BlockReorder = {
    _instances: new Map(),

    /**
     * Инициализация drag-and-drop для контейнера.
     *
     * @param {string|Element} container - селектор или DOM-элемент контейнера
     * @param {Object} options
     * @param {string} options.apiEndpoint - URL для PATCH запроса (default: '/api/customer-daily/blocks/reorder')
     * @param {Function} options.onReorder - колбэк после успешной перестановки (ids)
     * @param {Function} options.onError - колбэк при ошибке
     * @param {string} options.cardSelector - селектор карточек (default: '[data-block-id]')
     * @param {string} options.handleSelector - селектор ручки перетаскивания (default: null, вся карточка)
     */
    init(container, options = {}) {
      const el = typeof container === 'string'
        ? document.querySelector(container)
        : container;

      if (!el) {
        console.warn('BlockReorder: контейнер не найден', container);
        return null;
      }

      // Удаляем предыдущий экземпляр, если есть
      this.destroy(el);

      const opts = {
        apiEndpoint: '/api/customer-daily/blocks/reorder',
        cardSelector: '[data-block-id]',
        handleSelector: null,
        onReorder: null,
        onError: null,
        ...options,
      };

      const state = {
        container: el,
        options: opts,
        dragging: null,
        placeholder: null,
        handlers: {},
      };

      this._setupDragAndDrop(state);
      this._instances.set(el, state);

      return state;
    },

    /**
     * Уничтожение экземпляра.
     */
    destroy(container) {
      const el = typeof container === 'string'
        ? document.querySelector(container)
        : container;

      if (!el) return;

      const state = this._instances.get(el);
      if (!state) return;

      // Удаляем обработчики
      if (state.handlers.mousedown) {
        el.removeEventListener('mousedown', state.handlers.mousedown);
      }

      this._instances.delete(el);
    },

    /**
     * Обновление после динамической загрузки карточек.
     */
    refresh(container) {
      const el = typeof container === 'string'
        ? document.querySelector(container)
        : container;

      const state = this._instances.get(el);
      if (!state) return;

      // Переинициализируем
      this._setupDragAndDrop(state);
    },

    /**
     * Основная настройка drag-and-drop.
     */
    _setupDragAndDrop(state) {
      const { container, options } = state;

      // Добавляем стили для курсора на карточках
      this._applyDragStyles(container, options.cardSelector, options.handleSelector);

      // Основной обработчик mousedown
      const handleMouseDown = (e) => {
        // Игнорируем клики на интерактивных элементах
        // ВАЖНО: details/summary для раскрытия настроек блока
        if (e.target.closest('input, textarea, button, a, select, [contenteditable], details, summary')) {
          return;
        }

        // Если есть handleSelector, проверяем, что клик был на ручке
        if (options.handleSelector) {
          if (!e.target.closest(options.handleSelector)) {
            return;
          }
        }

        const card = e.target.closest(options.cardSelector);
        if (!card) return;

        e.preventDefault();
        this._startDrag(state, card, e);
      };

      state.handlers.mousedown = handleMouseDown;
      container.addEventListener('mousedown', handleMouseDown);
    },

    _applyDragStyles(container, cardSelector, handleSelector) {
      const cards = container.querySelectorAll(cardSelector);
      cards.forEach(card => {
        if (handleSelector) {
          const handle = card.querySelector(handleSelector);
          if (handle) {
            handle.style.cursor = 'grab';
          }
        } else {
          // Добавляем индикатор перетаскивания в шапку карточки
          if (!card.querySelector('.drag-handle-indicator')) {
            const indicator = document.createElement('div');
            indicator.className = 'drag-handle-indicator';
            indicator.innerHTML = '⋮⋮';
            indicator.title = 'Перетащите для изменения порядка';
            // Ищем шапку карточки (obs-card-header или первый ребёнок)
            const header = card.querySelector('.obs-card-header, .wz-card-header, .card-header');
            if (header) {
              // Вставляем ручку в начало шапки
              header.style.position = 'relative';
              header.insertBefore(indicator, header.firstChild);
            } else {
              // Если шапки нет - в начало карточки
              card.style.position = 'relative';
              card.insertBefore(indicator, card.firstChild);
            }
          }
        }
      });
    },

    _startDrag(state, card, e) {
      const { container, options } = state;

      // Запоминаем начальное состояние
      state.dragging = card;
      state.startY = e.clientY;
      state.startX = e.clientX;

      // Добавляем класс перетаскивания
      card.classList.add('block-dragging');
      card.style.opacity = '0.7';
      card.style.zIndex = '1000';

      // Создаём placeholder
      state.placeholder = document.createElement('div');
      state.placeholder.className = 'block-placeholder';
      state.placeholder.style.cssText = `
        height: ${card.offsetHeight}px;
        border: 2px dashed #3b82f6;
        border-radius: 6px;
        background: #eff6ff;
        margin: 4px 0;
      `;
      card.parentNode.insertBefore(state.placeholder, card.nextSibling);

      // Обработчики mousemove и mouseup
      const handleMouseMove = (e) => this._onDrag(state, e);
      const handleMouseUp = (e) => {
        document.removeEventListener('mousemove', handleMouseMove);
        document.removeEventListener('mouseup', handleMouseUp);
        this._endDrag(state, e);
      };

      document.addEventListener('mousemove', handleMouseMove);
      document.addEventListener('mouseup', handleMouseUp);
    },

    _onDrag(state, e) {
      const { container, options, dragging, placeholder } = state;
      if (!dragging || !placeholder) return;

      // Находим карточку под курсором
      const cards = Array.from(container.querySelectorAll(options.cardSelector));
      const mouseY = e.clientY;

      for (const card of cards) {
        if (card === dragging) continue;

        const rect = card.getBoundingClientRect();
        const midY = rect.top + rect.height / 2;

        if (mouseY < midY) {
          // Вставляем placeholder перед карточкой
          if (placeholder.nextSibling !== card) {
            card.parentNode.insertBefore(placeholder, card);
          }
          break;
        } else if (cards.indexOf(card) === cards.length - 1 ||
                   (cards[cards.indexOf(card) + 1] === dragging && cards.indexOf(card) === cards.length - 2)) {
          // Последняя карточка — вставляем после
          if (card.nextSibling !== placeholder) {
            card.parentNode.insertBefore(placeholder, card.nextSibling);
          }
        }
      }
    },

    _endDrag(state, e) {
      const { container, options, dragging, placeholder } = state;
      if (!dragging) return;

      // Убираем стили перетаскивания
      dragging.classList.remove('block-dragging');
      dragging.style.opacity = '';
      dragging.style.zIndex = '';

      // Вставляем карточку на место placeholder
      if (placeholder && placeholder.parentNode) {
        placeholder.parentNode.insertBefore(dragging, placeholder);
        placeholder.remove();
      }

      state.dragging = null;
      state.placeholder = null;

      // Собираем новый порядок ID (поддержка data-block-id и data-tile-id)
      const ids = Array.from(container.querySelectorAll(options.cardSelector))
        .map(card => {
          const id = card.dataset.blockId || card.dataset.tileId;
          return id ? parseInt(id, 10) : NaN;
        })
        .filter(id => !isNaN(id));

      // Отправляем на сервер
      this._saveOrder(state, ids);
    },

    async _saveOrder(state, ids) {
      const { options } = state;

      try {
        const resp = await fetch(options.apiEndpoint, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ block_ids: ids }),
        });

        if (!resp.ok) {
          const err = await resp.json().catch(() => ({}));
          throw new Error(err.detail || `HTTP ${resp.status}`);
        }

        const result = await resp.json();

        if (options.onReorder) {
          options.onReorder(ids, result);
        }

        // Кратковременная индикация успеха
        this._flashSuccess(state.container);

      } catch (e) {
        console.error('BlockReorder: ошибка сохранения порядка', e);
        if (options.onError) {
          options.onError(e);
        }
      }
    },

    _flashSuccess(container) {
      container.style.transition = 'box-shadow 0.3s';
      container.style.boxShadow = '0 0 0 2px #10b981';
      setTimeout(() => {
        container.style.boxShadow = '';
      }, 600);
    },
  };

  // CSS для перетаскивания
  const style = document.createElement('style');
  style.textContent = `
    .drag-handle-indicator {
      position: absolute;
      left: 0;
      top: 50%;
      transform: translateY(-50%);
      width: 24px;
      height: 32px;
      display: flex;
      align-items: center;
      justify-content: center;
      color: #9ca3af;
      font-size: 14px;
      letter-spacing: 1px;
      cursor: grab;
      user-select: none;
      z-index: 2;
      opacity: 0.4;
      transition: opacity 0.15s, color 0.15s, background 0.15s;
      border-radius: 4px;
    }
    .drag-handle-indicator:hover {
      opacity: 1;
      color: #3b82f6;
      background: rgba(59, 130, 246, 0.08);
    }
    .drag-handle-indicator:active {
      cursor: grabbing;
      color: #1d4ed8;
    }
    .block-dragging {
      transition: none !important;
      box-shadow: 0 8px 24px rgba(0,0,0,0.2) !important;
      transform: scale(1.02);
      z-index: 1000 !important;
      opacity: 0.95 !important;
    }
    .block-dragging .drag-handle-indicator {
      opacity: 1 !important;
      color: #1d4ed8 !important;
      cursor: grabbing !important;
    }
    .block-placeholder {
      transition: height 0.15s ease;
      border: 2px dashed #3b82f6 !important;
      background: linear-gradient(135deg, #eff6ff 0%, #dbeafe 100%) !important;
    }
    [data-block-id] {
      transition: transform 0.15s ease, box-shadow 0.15s ease;
    }
    [data-block-id]:hover .drag-handle-indicator {
      opacity: 0.8;
    }
    /* Настройка позиции для obs-card-header */
    .obs-card-header { padding-left: 28px !important; }
    .obs-card-header .drag-handle-indicator { left: 2px; }
  `;
  document.head.appendChild(style);

  // Экспорт
  window.BlockReorder = BlockReorder;

})();
