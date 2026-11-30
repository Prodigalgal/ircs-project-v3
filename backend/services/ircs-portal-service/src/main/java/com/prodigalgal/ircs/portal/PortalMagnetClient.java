package com.prodigalgal.ircs.portal;

import com.prodigalgal.ircs.common.outbound.DefaultOutboundAddressResolver;
import com.prodigalgal.ircs.common.outbound.JdkOutboundTransport;
import com.prodigalgal.ircs.common.outbound.OutboundHttpClient;
import com.prodigalgal.ircs.common.outbound.OutboundHttpPolicy;
import com.prodigalgal.ircs.common.outbound.OutboundHttpRequest;
import com.prodigalgal.ircs.common.outbound.OutboundHttpResponse;
import com.prodigalgal.ircs.common.outbound.OutboundUrlPolicy;
import com.prodigalgal.ircs.common.security.InternalServiceAuthHeaders;
import java.io.IOException;
import java.time.Duration;
import java.util.List;
import java.util.UUID;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;
import org.springframework.util.StringUtils;
import tools.jackson.core.JacksonException;
import tools.jackson.core.type.TypeReference;
import tools.jackson.databind.ObjectMapper;

@Component
class PortalMagnetClient {

    private static final TypeReference<List<PortalMovieDetailResponse.MagnetLink>> LINKS_TYPE =
            new TypeReference<>() {};

    private final ObjectMapper objectMapper;
    private final OutboundHttpClient httpClient;
    private final String baseUrl;
    private final String serviceToken;
    private final OutboundHttpPolicy policy;

    PortalMagnetClient(ObjectMapper objectMapper, ObjectProvider<OutboundHttpClient> httpClient,
            @Value("${app.portal.magnet.base-url:${APP_GATEWAY_MAGNET_BASE_URL:http://ircs-magnet-service:8080}}")
            String baseUrl,
            @Value("${app.magnet.internal-access.token:${APP_MAGNET_SERVICE_TOKEN:}}") String serviceToken,
            @Value("${app.portal.magnet.timeout:PT2S}") Duration timeout) {
        this.objectMapper = objectMapper;
        this.httpClient = httpClient.getIfAvailable(() -> new OutboundHttpClient(
                new OutboundUrlPolicy(new DefaultOutboundAddressResolver()), new JdkOutboundTransport()));
        this.baseUrl = baseUrl.replaceFirst("/+$", "");
        this.serviceToken = serviceToken;
        this.policy = OutboundHttpPolicy.internalService(timeout).withCallerCircuitBreakerKey("portal-magnet-delivery");
    }

    List<PortalMovieDetailResponse.MagnetLink> findApproved(UUID id) {
        if (!StringUtils.hasText(serviceToken)) {
            throw new Unavailable("Magnet delivery service token is not configured");
        }
        String uri = baseUrl + "/internal/v1/magnets/unified/" + id + "/approved";
        try {
            OutboundHttpRequest request = InternalServiceAuthHeaders.apply(
                    OutboundHttpRequest.get(uri, policy), "ircs-portal-service", serviceToken, "magnet:read-approved");
            OutboundHttpResponse response = httpClient.execute(request);
            if (response.statusCode() != 200) {
                throw new Unavailable("Magnet delivery returned HTTP " + response.statusCode());
            }
            List<PortalMovieDetailResponse.MagnetLink> links = objectMapper.readValue(response.body(), LINKS_TYPE);
            if (links == null) {
                throw new Unavailable("Magnet delivery returned no list");
            }
            return links;
        } catch (IOException | JacksonException | IllegalArgumentException ex) {
            throw new Unavailable("Unable to retrieve magnet links");
        } catch (InterruptedException ex) {
            Thread.currentThread().interrupt();
            throw new Unavailable("Magnet delivery interrupted");
        }
    }

    static final class Unavailable extends RuntimeException {

        Unavailable(String message) {
            super(message);
        }
    }
}
