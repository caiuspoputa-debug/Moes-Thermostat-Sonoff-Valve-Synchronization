# Actualizare la 0.2.7 prin HACS

## Ce se schimbă

Termostatul Moes poate confirma cu întârziere temperatura afișată la oprire.
Integrarea verifică separat modul de funcționare și temperatura, inclusiv după
expirarea celor 20 de secunde în care urmărește confirmările comenzilor.

Dacă ultima temperatură de lucru a fost 23 °C și valva Sonoff arată 7 °C
la oprire, următoarea pornire din Moes folosește din nou 23 °C.
Dacă la oprire valva mai raportează pentru scurt timp aceleași 23 °C,
integrarea așteaptă schimbarea temperaturii înainte să învețe noua valoare
antiîngheț.

În ambele sensuri, valoarea de rezervă configurată și temperaturile antiîngheț
cunoscute în zonă sunt rezervate protecției, cu o toleranță de 0,05 °C.
Pentru a recunoaște confirmările întârziate, integrarea ține cont și de
valorile antiîngheț anterioare pe durata sesiunii curente.

## Instalare

1. Deschide HACS în Home Assistant și caută **Moes Thermostat – Sonoff Valve Synchronization**.
2. Selectează actualizarea la **v0.2.7** și descarc-o.
3. Repornește Home Assistant.
4. În **Setări → Dispozitive și servicii**, verifică versiunea integrării **Tuya ↔ Sonoff Climate Bridge**.

Păstrează zonele, entitățile și opțiunile existente. Formatul datelor salvate
rămâne același. La pornirea Home Assistant, integrarea verifică memoria
și așteaptă următoarea schimbare fără să comande dispozitivele.

Dacă versiunea veche a pierdut deja temperatura de lucru și singura valoare
salvată este cea antiîngheț, setează o dată temperatura dorită pe Moes sau
pe o valvă Sonoff în modul de încălzire. Integrarea nu poate deduce temperatura
pierdută.

## Verificare după actualizare

- Schimbă temperatura pe Moes în timpul încălzirii. Valvele din zonă trebuie
  să preia temperatura aleasă.
- Schimbă temperatura pe o valvă în modul de încălzire. Moes și celelalte
  valve din zonă trebuie să preia noua valoare.
- La oprire, dacă afișarea antiîngheț este activă, Moes arată valoarea de
  protecție. La repornirea din Moes, verifică revenirea la ultima temperatură
  de lucru. Integrarea așteaptă confirmarea încălzirii înainte de a trimite
  temperatura către valvă.
