# Maksymalne Ceny Paliw GOV.PL v1.6.7

Poprawiono odczyt aktualnych publikacji cen paliw po zmianie formatu zapowiedzi GOV.PL.

- Obsługa ceny oleju napędowego bez jednostki `zł/l` w skróconej zapowiedzi publikacji.
- Przywrócenie poprawnego odczytu cen obowiązujących 11 grudnia 2026 r.
- Zabezpieczenie przed łączeniem cen pochodzących z różnych artykułów GOV.PL.
- Zachowanie walidacji niekompletnych danych i wcześniejszych formatów publikacji.
- Doprecyzowanie ostrzeżenia, gdy nowa publikacja ma niezrozumiały format cen lub dat.
