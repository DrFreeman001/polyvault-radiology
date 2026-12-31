[🇬🇧 English](README.md) | 🇫🇷 **Français**

# PolyVault Radiology

**Bibliothèque d'imagerie médicale et dentaire 3D légère et 100 % locale, viewer MPR/Volume 3D, anonymiseur Zéro-PHI et export anatomique imprimable (FR/EN).**

> **Avertissement non clinique :** PolyVault Radiology est un poste local de recherche, d'archivage, de pédagogie et de prototypage d'impression 3D. Il n'est **pas certifié CE MDR Classe IIa** ni **homologué FDA 510(k)** pour le diagnostic clinique ou le soin patient.

---

## Fonctionnalités principales

- **100 % Imagerie Médicale (zéro surcharge Maker/CAO) :** Indexe uniquement `.dcm`, `.dicom` (CBCT, Scanner CT, IRM), `.pano`, `.rvg` (radios dentaires 2D), `.nii`, `.nii.gz` (NIfTI-1) et `.nrrd` (NRRD). Sans OpenCASCADE, sans Draco ni outils Maker (`~50 %` plus léger).
- **Viewer MPR 3 Plans & Volume 3D WebGL2 GPU 60 FPS :** Coupes Axiale / Coronale / Sagittale interactives avec fenêtrages Hounsfield (`WL/WW`), **netteté 2D GPU 16-bit WebGL2** temps réel (`< 2 ms` sur Intel Arc / AMD Radeon / NVIDIA), **raymarcher volumique 3D WebGL2 `Data3DTexture`** (5 modes Blinn-Phong Os Cinématique / Arcade Dentaire / Translucide / MIP / Rayon-X avec interpolation trilinéaire matérielle), recadrage ROI 3D et réduction des artéfacts métalliques (`MAR`).
- **Débruitage GPU Local & Studio IA Illustratif Opt-In (Non-Diagnostique, Zéro-PHI) :** Débruitage neuronal 100 % hors-ligne via **ONNX Runtime DirectML** (`MIT FFDNet-Gray` sur Intel Arc et AMD Radeon ; NVIDIA CUDA auto-détecté) et embellissement illustratif opt-in **Google Gemini Image** (`gemini-2.5-flash-image`, pixels seuls, zéro métadonnée patient, badge non-clinique explicite) avec comparateur Avant/Après.
- **Extraction Anatomique Imprimable (`.stl` & Rachis Monobloc `PLA + TPU` `.3mf`) :** Génère des crânes/os étanches (`.stl`) ou des assemblages rachis/articulations monobloc avec disques, tendons, ancrages mécaniques, coupes d'ostéotomie (pions/aimants) et socle biseauté `ANON-XXXX` 1:1 (`.3mf`), prévisualisés directement en 3D sans polluer la bibliothèque médicale.
- **Confidentialité Zéro-PHI & Pont `DentalVault 3D` :** Hachage patient `ANON-XXXXXXXX` automatique, exportateur anonymisé DICOM PS3.15 non destructif (interface + CLI `--anonymize-dicom`) et transfert anonymisé vers `DentalVault 3D` (`handoff_manifest.json`).
- **Catalogue Multi-Disques & NAS SMB Turbo :** Regroupement rapide par `SeriesInstanceUID`, recherche FTS5, modalités cliniques, collections, favoris, déduplication `BLAKE2b` + quarantaine et sauvegarde SQLite `.db.gz`.
- **Port local dédié :** Fonctionne sur `http://127.0.0.1:8775` (sans conflit avec `PolyVault 3D` sur `8765` ni `DentalVault 3D` sur `8766`).

---

## Démarrage rapide

### Installateur Windows (Recommandé)
Téléchargez `PolyVaultRadiology-1.1.0-setup.exe` depuis les [Releases GitHub](https://github.com/DrFreeman001/polyvault-radiology/releases) (installation utilisateur, sans droits administrateur).

### Exécution depuis les sources (Python 3.12+)
```powershell
pip install -r requirements.txt
python polyvault.py
```
Ou double-cliquez sur `Lancer_PolyVault_Radiology.bat` (FR) / `Launch_PolyVault_Radiology.bat` (EN).

### Anonymisation DICOM en ligne de commande
```powershell
python polyvault.py --anonymize-dicom "D:\Examens_Bruts" --anon-out "D:\Examens_Anonymises"
```

---

## Licence

Licence MIT — voir [LICENSE](LICENSE) et [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
