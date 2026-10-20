# Instalare / actualizare — versiunea 0.2.6

Data pregătirii: 20.10.2026.

## Corecția inclusă

Mesajul `OFF visual sync OK: Moes OFF / ...°C` este o confirmare de succes.
În versiunea 0.2.5 era înregistrat la nivelul WARNING. În 0.2.6 apare numai
la nivelul DEBUG, când jurnalizarea de depanare este activă.

Avertismentele privind reîncercările, avertismentele de siguranță și erorile
reale păstrează nivelurile existente. Nu au fost schimbate comenzile,
temporizările, logica de sincronizare, memoria persistentă sau configurarea.

## Actualizarea unei instalări existente din această arhivă

1. Fă o copie de siguranță a folderului existent
   `custom_components/tuya_sonoff_climate_bridge` din configurația Home Assistant.
2. Dezarhivează pachetul pe calculator.
3. Copiază folderul `custom_components/tuya_sonoff_climate_bridge` peste folderul
   cu același nume din configurația Home Assistant. Păstrează structura
   `custom_components/tuya_sonoff_climate_bridge/manifest.json`.
4. Repornește Home Assistant.
5. Verifică în informațiile integrării că versiunea încărcată este 0.2.6.

Păstrează intrările și zonele configurate. Nu șterge și nu adăuga din nou
integrarea, termostatele sau valvele. Entitățile selectate, opțiunile și datele
persistente folosesc aceleași identificatoare și același format.

## HACS

Această arhivă locală nu publică automat un release pe GitHub. Actualizarea
prin HACS devine disponibilă după publicarea fișierelor și a release-ului
`v0.2.6` în repository. Până atunci, folosește pașii de copiere de mai sus.

## Verificare după actualizare

- La următoarea oprire normală a unei zone configurate, confirmarea
  `OFF visual sync OK` nu trebuie să mai genereze un avertisment nou.
- Cu DEBUG activ, confirmarea de succes rămâne disponibilă pentru diagnostic.
- Mesajele `OFF visual sync retry` și `OFF visual sync FAILED` păstrează
  nivelurile WARNING, respectiv ERROR.
- Înregistrările deja existente în jurnal nu sunt șterse de această corecție.

## Validare și conținut

Pachetul este construit din arhiva 0.2.5 furnizată. Comparația surselor și a
arborilor de sintaxă verifică faptul că singura schimbare în codul executabil
este nivelul acestui mesaj de succes. Sunt verificate sintaxa Python,
fișierele JSON, versiunea, hash-urile fișierelor păstrate și integritatea ZIP.

Pachetul conține exclusiv integrarea și documentația sa. Nu conține automatizări
personale. Pregătirea locală nu instalează nimic pe Home Assistant și nu
confirmă funcționarea pe echipamentele reale.

## Revenire la versiunea anterioară

Restaurează folderul integrării din copia de siguranță sau din arhiva 0.2.5,
apoi repornește Home Assistant. Configurarea și formatul datelor persistente
nu sunt modificate de actualizarea 0.2.6.
