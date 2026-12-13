import SwiftUI
import QuickLook

/// A document in Quick Look, to present full screen.
///
/// `QLPreviewController` draws no bars, and so no way out, unless it's in a navigation
/// controller. On its own in a full-screen cover it could only be closed with an unmarked
/// swipe, and on iOS 27 not at all. SwiftUI's `.quickLookPreview` isn't used instead
/// because it opens photos with its controls hidden.
struct QuickLookPreviewView: UIViewControllerRepresentable {
    let url: URL

    @Environment(\.dismiss) private var dismiss

    func makeCoordinator() -> Coordinator {
        Coordinator(url: url)
    }

    func makeUIViewController(context: Context) -> UINavigationController {
        let preview = QLPreviewController()
        preview.dataSource = context.coordinator
        preview.delegate = context.coordinator
        preview.navigationItem.leftBarButtonItem = UIBarButtonItem(
            systemItem: .close,
            primaryAction: UIAction { _ in dismiss() }
        )
        return UINavigationController(rootViewController: preview)
    }

    func updateUIViewController(_ controller: UINavigationController, context: Context) {
        guard context.coordinator.url != url else { return }
        context.coordinator.url = url
        (controller.viewControllers.first as? QLPreviewController)?.reloadData()
    }

    class Coordinator: NSObject, QLPreviewControllerDataSource, QLPreviewControllerDelegate {
        var url: URL

        init(url: URL) {
            self.url = url
        }

        func numberOfPreviewItems(in controller: QLPreviewController) -> Int { 1 }

        func previewController(_ controller: QLPreviewController, previewItemAt index: Int) -> QLPreviewItem {
            url as NSURL
        }

        /// Hides Markup: the preview is a temporary copy, so a drawing would be lost on
        /// close. Saying so matters, because without an answer Quick Look offers it.
        func previewController(
            _ controller: QLPreviewController, editingModeFor previewItem: QLPreviewItem
        ) -> QLPreviewItemEditingMode {
            .disabled
        }
    }
}
