**Rovinieta apare și după schimbarea numărului de înmatriculare**

O rovinietă mutată pe un număr nou (sau cumpărată în afara contului) poate lipsi din datele contului eToll, chiar dacă portalul o confirmă. În acest caz, senzorul arăta „Necunoscut”, iar „Valabilitate rovinietă” arăta „Expirată sau lipsă” ([#33](https://github.com/cnecrea/tollro/issues/33)).

Acum, pentru vehiculele fără o rovinietă valabilă cunoscută, integrarea face verificarea oficială, aceeași ca pe pagina „Verificare rovinietă” din portalul eToll. Afișează data de expirare, începutul valabilității și seria.

**De știut**
- Serverul eToll limitează numărul de verificări, așa că un vehicul se verifică cel mult o dată la 12 ore. Reîncărcarea integrării face verificarea imediat.
- Dacă verificarea nu este disponibilă, rămâne ultimul rezultat, iar restul datelor se actualizează normal.
- Verificarea doar citește informații; nu modifică nimic în cont.

**Actualizare**
Instanțele existente funcționează mai departe, fără reconfigurare. Necesită în continuare Home Assistant 2025.11 sau mai nou.
