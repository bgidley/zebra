// swift-tools-version: 6.0
// Zebra Work menu-bar app (#350, WZ7 of #334). Pure logic lives in ZebraWorkCore (unit-tested
// with `swift test`); the AppKit shell is the ZebraWork executable. build-app.sh assembles the
// .app bundle around the release binary.
import PackageDescription

let package = Package(
    name: "ZebraWork",
    platforms: [.macOS(.v14)],
    products: [
        .executable(name: "ZebraWork", targets: ["ZebraWork"]),
        .library(name: "ZebraWorkCore", targets: ["ZebraWorkCore"]),
    ],
    targets: [
        .target(name: "ZebraWorkCore"),
        .executableTarget(name: "ZebraWork", dependencies: ["ZebraWorkCore"]),
        .testTarget(name: "ZebraWorkCoreTests", dependencies: ["ZebraWorkCore"]),
    ]
)
