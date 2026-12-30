; PolyVault Radiology — Per-user Windows Installer (Inno Setup 6, no admin rights required)
; Retains Radiology AppId & DefaultDirName so upgrading cleanly replaces legacy PolyVault3D-Radiology
; and deletes stale _internal/OCP (~171 MB) bloat via [InstallDelete].

#ifndef AppName
  #define AppName "PolyVault Radiology"
#endif
#ifndef AppVersion
  #define AppVersion "1.0.2"
#endif
#ifndef OutputBaseName
  #define OutputBaseName "PolyVaultRadiology-" + AppVersion + "-setup"
#endif
#define AppIdVal "{{B7E42F19-3C8A-4E6D-9F21-8A5D7C3E1B94}"
#define DirNameVal "PolyVault3D-Radiology"
#define Root ".." + "\.."

[Setup]
AppId={#AppIdVal}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=DrFreeman001
AppPublisherURL=https://github.com/DrFreeman001/polyvault-radiology
AppSupportURL=https://github.com/DrFreeman001/polyvault-radiology/issues
DefaultDirName={autopf}\{#DirNameVal}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
LicenseFile={#Root}\LICENSE
SetupIconFile={#Root}\docs\assets\polyvault.ico
OutputDir={#Root}\dist
OutputBaseFilename={#OutputBaseName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\PolyVaultRadiology.exe
UninstallDisplayName={#AppName} {#AppVersion}

[Languages]
Name: "fr"; MessagesFile: "compiler:Languages\French.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
fr.MenuOpenRad=Ouvrir dans PolyVault Radiology
en.MenuOpenRad=Open in PolyVault Radiology
fr.ContextMenu=Ajouter au menu clic droit de l'Explorateur Windows (.dcm, .pano, .rvg, .nii, .nrrd)
en.ContextMenu=Add to Windows Explorer right-click menu (.dcm, .pano, .rvg, .nii, .nrrd)

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "contextmenu"; Description: "{cm:ContextMenu}"

[InstallDelete]
; Clean out legacy PolyVault 3D Maker/OCP bloat when upgrading an earlier PolyVault3D-Radiology install
Type: filesandordirs; Name: "{app}\_internal"
Type: files; Name: "{app}\PolyVault3D.exe"
Type: files; Name: "{app}\PolyVault3D-cli.exe"
Type: files; Name: "{app}\PolyVaultThumbProvider.dll"
Type: files; Name: "{autoprograms}\PolyVault 3D Radiology.lnk"
Type: files; Name: "{autodesktop}\PolyVault 3D Radiology.lnk"

[Files]
Source: "{#Root}\dist\PolyVaultRadiology\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#Root}\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#Root}\THIRD_PARTY_NOTICES.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\PolyVaultRadiology.exe"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\PolyVaultRadiology.exe"; Tasks: desktopicon

[Registry]
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.dcm\shell\polyvault3d_rad.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpenRad}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.dcm\shell\polyvault3d_rad.open"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\PolyVaultRadiology.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.dcm\shell\polyvault3d_rad.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVaultRadiology.exe"" --open ""%1"""; Tasks: contextmenu

Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.dicom\shell\polyvault3d_rad.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpenRad}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.dicom\shell\polyvault3d_rad.open"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\PolyVaultRadiology.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.dicom\shell\polyvault3d_rad.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVaultRadiology.exe"" --open ""%1"""; Tasks: contextmenu

Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.pano\shell\polyvault3d_rad.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpenRad}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.pano\shell\polyvault3d_rad.open"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\PolyVaultRadiology.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.pano\shell\polyvault3d_rad.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVaultRadiology.exe"" --open ""%1"""; Tasks: contextmenu

Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.rvg\shell\polyvault3d_rad.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpenRad}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.rvg\shell\polyvault3d_rad.open"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\PolyVaultRadiology.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.rvg\shell\polyvault3d_rad.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVaultRadiology.exe"" --open ""%1"""; Tasks: contextmenu

Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.nii\shell\polyvault3d_rad.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpenRad}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.nii\shell\polyvault3d_rad.open"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\PolyVaultRadiology.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.nii\shell\polyvault3d_rad.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVaultRadiology.exe"" --open ""%1"""; Tasks: contextmenu

Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.nrrd\shell\polyvault3d_rad.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpenRad}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.nrrd\shell\polyvault3d_rad.open"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\PolyVaultRadiology.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.nrrd\shell\polyvault3d_rad.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVaultRadiology.exe"" --open ""%1"""; Tasks: contextmenu

Root: HKA; Subkey: "Software\Classes\Directory\shell\polyvault3d_rad.open"; ValueType: string; ValueName: ""; ValueData: "{cm:MenuOpenRad}"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\Directory\shell\polyvault3d_rad.open"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\PolyVaultRadiology.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\Directory\shell\polyvault3d_rad.open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\PolyVaultRadiology.exe"" --open ""%1"""; Tasks: contextmenu

[Run]
Filename: "{app}\PolyVaultRadiology.exe"; Description: "{cm:LaunchProgram,{#StringChange(AppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent
