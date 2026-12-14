export class DiscoveryBodyResponse extends Response {
  readonly started = Promise.withResolvers<void>()
  readonly result = Promise.withResolvers<string>()
  override text(): Promise<string> {
    this.started.resolve()
    return this.result.promise
  }
}
