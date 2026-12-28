# Maksymalne Ceny Paliw GOV.PL v1.6.9

Naprawiono pobieranie obwieszczeń z Monitora Polskiego, gdy serwer przesyła plik PDF w częściach.

- Integracja pobiera cały dokument przed odczytem cen.
- Sprawdza nagłówek, zakończenie i rozmiar pliku.
- Po niepełnym pobraniu lub zerwaniu połączenia ponawia próbę jeden raz.
- Logi debugowania pomagają odróżnić niepełny plik od błędu odczytu PDF.
