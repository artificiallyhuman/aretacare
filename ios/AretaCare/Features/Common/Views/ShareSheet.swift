import SwiftUI

struct ShareSheet: UIViewControllerRepresentable {
    let activityItems: [Any]

    func makeUIViewController(context: Context) -> UIActivityViewController {
        UIActivityViewController(activityItems: activityItems, applicationActivities: nil)
    }

    func updateUIViewController(_ uiViewController: UIActivityViewController, context: Context) {}
}

/// A temporary file (an exported Health Profile, a downloaded document) to show in a
/// sheet. Sheets for one are presented by the file itself (`sheet(item:)`), not by a flag
/// set beside it: a flag's sheet can be drawn before the screen has seen the file, and then
/// stays blank until something else redraws the screen. The chat's sharing sheet did
/// (Nov 28, 2026), and the Documents list's Share had the same setup.
struct TempFile: Identifiable {
    let url: URL
    var id: URL { url }
}

extension View {
    /// Shows the share sheet for `file` while it's set, and deletes the file once the sheet
    /// has been dismissed: these are copies of health records in tmp.
    func shareSheet(for file: Binding<TempFile?>) -> some View {
        modifier(TempFileShareSheet(file: file))
    }
}

private struct TempFileShareSheet: ViewModifier {
    @Binding var file: TempFile?
    /// The file being shared, kept for removal on dismiss (`file` is nil by then). Not
    /// removed on the sheet's disappearance: an activity presented over the sheet (Mail,
    /// Print) may still be reading it.
    @State private var shown: URL?

    func body(content: Content) -> some View {
        content
            .onChange(of: file?.url) { _, url in
                if let url { shown = url }
            }
            .sheet(item: $file, onDismiss: {
                if let shown { try? FileManager.default.removeItem(at: shown) }
                shown = nil
            }) { file in
                ShareSheet(activityItems: [file.url])
            }
    }
}
