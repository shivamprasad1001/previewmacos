# Preview macOS v1.7.4 Release Notes

Welcome to **Preview macOS v1.7.4**! This bug-fix release resolves keyboard undo on Linux, preserves JPEG quality and file size when rotating and saving, fixes multi-image folder tab tracking and inspector filenames, prevents selection handles from being baked into saved images, and restores the sidebar when resizing the window back and forth.

---

### 🛠️ Fixes in v1.7.4

#### ⌨️ Keyboard Shortcuts (Issue #22)
* **Ctrl+Z Undo on Linux:** Deduplicated window-level toolbar `QShortcut` bindings against menu `QAction` shortcuts (including menu-only actions such as `Ctrl+Shift+I`), resolving the ambiguous shortcut overload that caused Qt to ignore `Ctrl+Z`.

#### 🖼️ Image Saving, Quality & Folder Tabs (Issues #23 & #24)
* **Preserve JPEG quality and size on rotate + save:** `save_with_annotations()` now encodes JPEGs via Pillow (`quality=95`, `subsampling=0`, `optimize=True`) while preserving source `dpi` and `exif` metadata, instead of re-encoding through `QPixmap.save()` at Qt's default `quality=75`.
* **Per-image tracking in folder tabs:** Multi-image and folder tabs now track per-page dirty state and source paths (`page_file_path`, `active_file_path`, `save_images_in_place()`), so editing and saving one image updates only that file without mixing up paths.
* **Inspector filenames & metadata:** Both the Inspector side panel and `Cmd+I` / `Ctrl+I` Inspector dialog now display the active image's filename, file size, and format when browsing a folder of images.
* **Clean saved annotations:** Selection borders and blue resize handles (`#0a84ff`) are no longer baked into saved images or PDFs when saving while an annotation is selected.

#### 🪟 Responsive Sidebar (Issue #25)
* **Restore sidebar on resize:** Resizing a window narrower than `820px` and then widening it back to `>= 820px` now smoothly restores an auto-collapsed sidebar (and handles rapid back-and-forth resizing without leaving the sidebar disabled), while keeping a manually hidden sidebar hidden.

---

### ⬆️ Installing / Upgrading
If you are on v1.7.3, you can update via **Help → Check for Updates**. Or install v1.7.4 manually on Debian/Ubuntu:

```bash
sudo apt install ./preview-app_1.7.4_amd64.deb
```

Windows users can run `Preview-Setup-v1.7.4.exe` over the existing install.

### ✅ Verify your download
Compare the hash of your downloaded file with `SHA256SUMS.txt` on the release page:

```bash
sha256sum preview-app_1.7.4_amd64.deb
```
