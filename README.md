<!-- auto-mas:i18n
{
  "display_name_i18n": {
    "de_DE": "MuMu-Emulatoradapter",
    "sv_SE": "MuMu-emulatoradapter",
    "zh_TW": "MuMu 模擬器適配",
    "zh_CN": "MuMu 模拟器适配",
    "en": "MuMu Emulator Adapter",
    "ja": "MuMu エミュレーター"
  },
  "description_i18n": {
    "de_DE": "Verwaltet Start, Stopp und Einstellungen des MuMu-Emulators.",
    "sv_SE": "Hantera start, stopp och inställningar för MuMu-emulatorn.",
    "zh_TW": "MuMu 模擬器適配",
    "zh_CN": "MuMu 模拟器适配",
    "en": "MuMu emulator lifecycle and settings",
    "ja": "MuMu エミュレーター管理"
  },
  "tags_i18n": {
    "de_DE": ["Emulator"],
    "sv_SE": ["Emulator"],
    "zh_TW": ["模擬器"],
    "zh_CN": [
      "模拟器"
    ],
    "en": [
      "emulator"
    ],
    "ja": [
      "エミュレーター"
    ]
  }
}
-->

# MuMu 模拟器适配

通过 AUTO-MAS 游戏管理发现或手动添加安装，选择设备后即可托管。支持设置、稳定模式和配置恢复；恢复失败记录后留待下次尝试。

## 安装与发布

发行包为 `auto-mas-mumu-adapter`，插件 ID 为 `mumu_adapter`。
适用于 Python 3.12，宿主 SDK 版本须与 [pyproject.toml](pyproject.toml) 中的 `auto-mas-core` 依赖一致。
通过插件市场安装时由宿主提供 core，独立安装时需要提供兼容的 SDK wheel。

在 [PyPI 项目设置](https://pypi.org/manage/project/auto-mas-mumu-adapter/settings/publishing/) 核对可信发布者。
项目名填 `auto-mas-mumu-adapter`，仓库所有者填 `AUTO-MAS-Project`，仓库名填 `auto-mas-plugin-game-mumu`，工作流文件名填 `publish.yml`，环境名填 `pypi`。

默认分支和 PR 按插件声明匹配主仓的 `sdk/v*` 标签，验证构建和安装。手动运行 `publish.yml` 进行双平台严格验收，不上传。发布时，在默认分支的提交上打与 `pyproject.toml` 版本一致的 `v` 标签并推送；GitHub Actions 通过 Trusted Publishing 上传分发包。
