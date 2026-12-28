# AdGuard Home на NTX

Пилот на RU VPS, 28 декабря 2026. Пилот перенесён с static_test на профиль iharz (10.16.0.3/32). Перед изменением проверьте соответствие адреса профилю в 3x-ui. При удалении профиля выключите пилот, чтобы его адрес не достался другому клиенту с фильтрацией.

- AdGuard Home v1.0.3, Linux amd64. Официальный архив https://github.com/AdguardTeam/AdGuardHome/releases/tag/v1.0.3, SHA-256 a0c599480f511178abec1fe1c05a7a7656a9772611618f1968243bd62ccabd2e.
- Сервис topvpn-adguard запускается после awg-quick@awg0, от пользователя adguardhome. DNS слушает 10.16.0.1:53, TCP и UDP. Админка доступна на 127.0.0.1:33008. Логин topvpn, пароль хранится только на NTX в /root/topvpn-adguard-password с правами 0600.
- Внешние резолверы https://1.1.1.1/dns-query и https://8.8.8.8/dns-query. IP в URL позволяют работать без начального DNS-запроса. Резервного открытого DNS нет. Журнал запросов и статистика отключены. AdGuard DNS filter обновляется каждые 24 часа.
- Таблица nftables topvpn_adguard перенаправляет только запросы с awg0 от 10.16.0.3 к 1.1.1.1 и 8.8.8.8 на порт 53. DNS в ключе сохраняется. Собственный DoH браузера, Android Private DNS и реклама с того же домена, что и контент, могут обходить фильтр.
- Откат через `sudo systemctl disable --now topvpn-adguard`. Служба сама удаляет свою таблицу nftables. Для включения используйте `sudo systemctl enable --now topvpn-adguard`.

## Восстановление

Установите бинарник в /usr/local/bin/AdGuardHome, создайте системного пользователя и группу adguardhome. Поместите unit в /etc/systemd/system/, файл nft в /etc/ и конфигурацию в /var/lib/topvpn-adguard/AdGuardHome.yaml. Замените заглушку пароля на локальный bcrypt-хеш. Каталог должен принадлежать adguardhome с правами 0700, конфигурация 0600. Предварительно загрузите фильтр из URL в конфигурации в data/filters/1.txt с тем же владельцем. Проверьте конфигурацию через --check-config и правила через nft -c -f, затем выполните systemctl daemon-reload и включите службу.

## Проверка

На профиле iharz к AdGuard DNS filter добавлен HaGeZi Pro++ (280039 правил на момент установки). Оба списка обновляются каждые 24 часа. При восстановлении загрузите второй список в data/filters/1798453876.txt. Для отката только Pro++ отключите его в разделе «Фильтры» AdGuard Home. На Mac через VPN запросы к ads.adfox.ru, top.mail.ru и ads.vk.com вернули 0.0.0.0, а ya.ru и 4pda.to сохранили рабочие адреса.

До переноса пилота изолированный клиент с ключом static_test (10.16.0.18/32) установил рукопожатие с awg0. При исходных адресах DNS запросы через UDP и TCP к doubleclick.net, googleadservices.com и adservice.google.com возвращали 0.0.0.0. Сайты topvpn.site, ya.ru, google.com и wikipedia.org получили реальные адреса. HTTPS к topvpn.site вернул 200. На eth0 во время проверки наблюдался трафик к резолверам по TCP 443 и не было пакетов на порт 53. После перезапуска службы повторная проверка прошла.
