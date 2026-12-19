; Inno Setup 6.5+。构建时通过 /D 传入 SourceDir、OutputDir 和 AppVersion。
#ifndef SourceDir
  #error Missing /DSourceDir
#endif
#ifndef OutputDir
  #error Missing /DOutputDir
#endif
#ifndef AppVersion
  #error Missing /DAppVersion
#endif
#if !FileExists(AddBackslash(SourceDir) + "MLA.exe") || !FileExists(AddBackslash(SourceDir) + "MLA-Select.exe")
  #error SourceDir must contain both MLA.exe and MLA-Select.exe
#endif

#define ProductName "MLA 多模态学习助手"
#define NumericVersion Copy(AppVersion, 1, Pos("-", AppVersion + "-") - 1)

[Setup]
AppId={{35DCD046-866C-49FF-B4BC-02B49916A130}
AppName={#ProductName}
AppVersion={#AppVersion}
VersionInfoVersion={#NumericVersion}
VersionInfoProductTextVersion={#AppVersion}
AppMutex=Local\MultimodalLearningAssistant.Desktop
SetupMutex=Local\MultimodalLearningAssistant.Setup
CloseApplications=no
MinVersion=10.0.22000
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\MultimodalLearningAssistant
DisableProgramGroupPage=yes
UninstallDisplayIcon={app}\MLA.exe
WizardStyle=modern
SourceDir={#SourceDir}
OutputDir={#OutputDir}
OutputBaseFilename=MLA-Setup-{#AppVersion}-x64
Compression=lzma2/max
SolidCompression=yes

[Languages]
Name: "zh_CN"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
; 仅安装本次构建产物。模型和课程由应用管理，存放在安装目录之外。
Source: "*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\{#ProductName}"; Filename: "{app}\MLA.exe"; WorkingDir: "{app}"
Name: "{userdesktop}\{#ProductName}"; Filename: "{app}\MLA.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\MLA.exe"; WorkingDir: "{app}"; Description: "{cm:LaunchProgram,{#ProductName}}"; Flags: postinstall nowait skipifsilent
