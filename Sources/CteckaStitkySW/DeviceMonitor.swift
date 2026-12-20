import Foundation
import IOKit

/// Hlídá, jestli je připojená tiskárna Brother (USB vendor 0x04F9) a čtečka
/// (sériový port /dev/tty.usb*). Kontrola každé 3 s – levné, čte jen IORegistry.
final class DeviceMonitor: ObservableObject {
    @Published private(set) var printerConnected: Bool?
    @Published private(set) var scannerConnected: Bool?
    private var timer: Timer?
    private var checks = 0
    private var diagSent = false

    init() {
        check()
        timer = Timer.scheduledTimer(withTimeInterval: 3, repeats: true) { [weak self] _ in self?.check() }
    }

    deinit { timer?.invalidate() }

    func check() {
        let devices = Self.usbDevices()
        let p = devices.contains(where: Self.isBrother)
        let s = Self.scannerPresent()
        if p != printerConnected { printerConnected = p }
        if s != scannerConnected { scannerConnected = s }
        checks += 1
        // Tiskárna se nenašla ani po ~10 s → jednou za spuštění pošli do telemetrie,
        // co IOKit vidí, ať jde příčina zjistit na dálku.
        if !p && !diagSent && checks >= 4 {
            diagSent = true
            Self.reportDiagnostics(devices)
        }
    }

    struct USBDevice { let vendor: Int; let product: Int; let name: String; let cls: String }

    static func isBrother(_ d: USBDevice) -> Bool {
        d.vendor == 0x04F9 || d.name.localizedCaseInsensitiveContains("brother") || d.name.hasPrefix("QL-")
    }

    /// Všechna USB zařízení z IORegistry. Záměrně bez filtru na idVendor v matching
    /// slovníku (ten na Big Sur tiskárnu nenašel) – vendor se čte z vlastností.
    static func usbDevices() -> [USBDevice] {
        var out: [USBDevice] = []
        var seen = Set<UInt64>()
        for cls in ["IOUSBHostDevice", "IOUSBDevice"] {
            var iterator: io_iterator_t = 0
            guard IOServiceGetMatchingServices(kIOMasterPortDefault, IOServiceMatching(cls), &iterator) == KERN_SUCCESS
            else { continue }
            defer { IOObjectRelease(iterator) }
            while true {
                let service = IOIteratorNext(iterator)
                if service == 0 { break }
                defer { IOObjectRelease(service) }
                var entryID: UInt64 = 0
                IORegistryEntryGetRegistryEntryID(service, &entryID)
                guard seen.insert(entryID).inserted else { continue }
                let name = (string(service, "USB Product Name") ?? string(service, "kUSBProductString")
                            ?? registryName(service)) ?? ""
                out.append(USBDevice(vendor: number(service, "idVendor") ?? -1,
                                     product: number(service, "idProduct") ?? -1,
                                     name: name, cls: cls))
            }
        }
        return out
    }

    private static func property(_ s: io_service_t, _ key: String) -> Any? {
        IORegistryEntryCreateCFProperty(s, key as CFString, kCFAllocatorDefault, 0)?.takeRetainedValue()
    }
    private static func number(_ s: io_service_t, _ key: String) -> Int? { (property(s, key) as? NSNumber)?.intValue }
    private static func string(_ s: io_service_t, _ key: String) -> String? { property(s, key) as? String }
    private static func registryName(_ s: io_service_t) -> String? {
        var buf = [CChar](repeating: 0, count: 128)
        return IORegistryEntryGetName(s, &buf) == KERN_SUCCESS ? String(cString: buf) : nil
    }

    static func scannerPresent() -> Bool {
        let devs = (try? FileManager.default.contentsOfDirectory(atPath: "/dev")) ?? []
        return devs.contains { $0.hasPrefix("tty.usb") || $0.hasPrefix("cu.usb") || $0.hasPrefix("ttyUSB") }
    }

    private static func reportDiagnostics(_ devices: [USBDevice]) {
        let list = devices.isEmpty ? "žádná" : devices.map {
            String(format: "%04x:%04x %@ [%@]", max($0.vendor, 0), max($0.product, 0), $0.name, $0.cls)
        }.joined(separator: "; ")
        // gethostname() jako Python (socket.gethostname) – ProcessInfo.hostName umí blokovat na DNS
        var hb = [CChar](repeating: 0, count: 256)
        gethostname(&hb, hb.count)
        let stroj = String(cString: hb).components(separatedBy: ".").first ?? "?"
        let body: [String: Any] = ["typ": "chyba", "stroj": stroj,
                                   "zprava": "diag: tiskárna nenalezena v IOKit. USB zařízení: \(list)".prefix(2000).description]
        var req = SupabaseConfig.request("/stitky_udalosti")
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("return=minimal", forHTTPHeaderField: "Prefer")
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        URLSession.shared.dataTask(with: req).resume()
    }
}
