"""MC-FLEET-003S: authenticated retained artifact reuse by the existing render coordinator."""
import prerender_handoff as h
import media_native_profile as n

class ReuseRenderStore(h.RenderStore):
    """Trusted local fixture: caller retains independent historical output pins."""
    def reuse_claimed(self,spec,source,artifact,manifest,prior,*,expected_pin,worker,epoch,now_tick,
                      prior_worker,prior_epoch,key_for_prior_worker,artifact_pin,manifest_pin):
        self.require_render_lease(spec,expected_pin=expected_pin,worker=worker,epoch=epoch,now_tick=now_tick)
        if prior is self or type(artifact) is not bytes or not 1<=len(artifact)<=n.MAX_OUTPUT or type(manifest) is not bytes or not 1<=len(manifest)<=32768:
            raise ValueError('retained evidence bounds or store refused')
        if n.digest(artifact)!=artifact_pin or n.digest(manifest)!=manifest_pin:
            raise ValueError('retained evidence pin mismatch')
        stored=prior.audit_render(spec,source,artifact,manifest,expected_pin=expected_pin,
                    worker=prior_worker,epoch=prior_epoch,key_for_worker=key_for_prior_worker)
        if stored.payload!=h.result(spec,artifact,manifest,expected_pin=expected_pin):
            raise ValueError('historical result differs')
        return artifact,manifest
