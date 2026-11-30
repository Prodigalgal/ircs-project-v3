package com.prodigalgal.ircs.magnet;

import com.prodigalgal.ircs.common.security.InternalServiceAccessPolicy;
import com.prodigalgal.ircs.common.security.InternalServiceAuthHeaders;
import java.time.Instant;
import java.util.Comparator;
import java.util.List;
import java.util.UUID;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.CacheControl;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

@RestController
@RequestMapping("/internal/v1/magnets/unified")
class MagnetDeliveryInternalController {

    private static final Comparator<DeliveredLink> DISPLAY_ORDER =
            Comparator.comparing(DeliveredLink::seeders, Comparator.nullsLast(Comparator.reverseOrder()))
                    .thenComparing(DeliveredLink::uploadDate, Comparator.nullsLast(Comparator.reverseOrder()))
                    .thenComparing(DeliveredLink::id);

    private final MagnetQueryService magnetQueryService;
    private final String serviceToken;

    MagnetDeliveryInternalController(MagnetQueryService magnetQueryService,
            @Value("${app.magnet.internal-access.token:${APP_MAGNET_SERVICE_TOKEN:}}") String serviceToken) {
        this.magnetQueryService = magnetQueryService;
        this.serviceToken = serviceToken;
    }

    @GetMapping("/{id}/approved")
    ResponseEntity<List<DeliveredLink>> findApproved(
            @PathVariable UUID id,
            @RequestHeader(value = InternalServiceAuthHeaders.SERVICE_ID, required = false) String caller,
            @RequestHeader(value = InternalServiceAuthHeaders.SERVICE_TOKEN, required = false) String token,
            @RequestHeader(value = InternalServiceAuthHeaders.SERVICE_SCOPES, required = false) String scopes) {
        InternalServiceAccessPolicy.require("Magnet delivery", serviceToken, "magnet:read-approved",
                caller, token, scopes);
        return ResponseEntity.ok().cacheControl(CacheControl.noStore()).body(
                magnetQueryService.findApprovedLinks(id).stream().map(DeliveredLink::from).sorted(DISPLAY_ORDER).toList());
    }

    record DeliveredLink(UUID id, String title, String link, String size, Instant uploadDate,
            String quality, String resolution, Integer seeders, String providerCode, List<String> tags) {

        static DeliveredLink from(MagnetLinkSummary link) {
            return new DeliveredLink(link.id(), link.title(), link.magnetUri(), link.sizeLabel(),
                    link.publishedAt(), link.quality(), link.resolution(), link.seeders(),
                    link.providerCode(), link.tags());
        }
    }
}
