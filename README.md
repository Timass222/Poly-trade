BTC Price Prediction & Auto-Trading Bot

Полностью автоматизированная система для алгоритмической торговли на Polymarket (Polygon Network). Бот предсказывает направление цены Bitcoin на 15-минутном таймфрейме, используя ансамбль ML-моделей, и автоматически исполняет сделки с продвинутым риск-менеджментом.

Архитектура системы
Проект состоит из двух ключевых компонентов:

ML Core: Ансамбль LightGBM + CatBoost для генерации вероятностей (см. Model Details).

Execution Engine: Python-бот для взаимодействия с блокчейном, управления ордерами и капиталом.

Торговый движок (Execution Engine)
Основной скрипт main.py реализует полный цикл торговли: от сбора данных до клейма наград.

1. Сбор данных (Multi-Source Data Fetching)
Используется ThreadPoolExecutor для параллельного запроса данных, чтобы минимизировать задержки (Latency):

Binance API: Свечи BTCUSDT, ETHUSDT (для корреляций) и текущий Funding Rate.

Polymarket (Gamma API): Поиск ближайшего рынка (Next 15-min candle).

Polymarket (CLOB API): Получение стакана (Orderbook) для умного ценообразования.

2. Логика исполнения (Smart Execution)
Бот не использует рыночные ордера (Market Orders), чтобы избежать проскальзывания. Вместо этого реализована стратегия Limit Orders:

Анализ стакана: Бот смотрит на Best Bid и Best Ask.

Join Bid: Если спред узкий (< 1.1 цента), бот встает в очередь по лучшей цене покупки.

Penny Jumping: Если спред широкий, бот ставит цену Best Bid + 0.01, чтобы стать первым в очереди.

Edge Protection: Цена лимитного ордера никогда не превышает расчетную "честную цену" (Fair Value = WinRate - Edge).

3. Управление ордерами (Order Lifecycle)
Timeout: Если лимитный ордер не исполнился за 60 секунд, он автоматически отменяется.

Refund: Средства за отмененные ордера возвращаются в виртуальный банкролл.

Auto-Redeem: После завершения события бот автоматически вызывает смарт-контракт Gnosis Safe для клейма выигрыша (функция redeem_all).

4. Риск-менеджмент (Risk Management)
Критерий Келли (Kelly Criterion): Размер позиции рассчитывается динамически на основе уверенности модели (WinRate) и текущего коэффициента (Odds).

Circuit Breaker (Предохранитель):

Если скользящая точность (Last 50 trades) падает ниже 51%, торговля останавливается.

Возобновление (Resume) происходит только если точность восстанавливается выше 53%.

Max Shares Cap: Защита от слишком крупных ставок на неликвидных рынках.

🧠 ML Model Details
Ensemble: Voting Classifier (CatBoost 50% + LightGBM 50%).

Features (31 шт):

Price: Log-returns, Volatility, Momentum.

Macro: BTC/ETH Correlation, Funding Rates.

Volume: Imbalance Ratio, VWAP deviation.

Training: Walk-Forward Validation на данных 2024-2025 гг.

Performance: ~55% Accuracy на тестовой выборке на трети сделок.

Приватные ключи хранятся только в .env и не загружаются в репозиторий.
Используется Circuit Breaker для защиты депозита от "тильта" модели.
Проверка IndexError и NetworkError на всех этапах (Binance, Poly API, Blockchain
